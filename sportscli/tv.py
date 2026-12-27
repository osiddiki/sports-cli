"""Live TV channels: free direct streams from public M3U playlists."""
from __future__ import annotations

import concurrent.futures
import functools
import json
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field, replace
from typing import NamedTuple, Optional

from . import providers, shows

class Playlist(NamedTuple):
    provider: str
    url: str
    only: Optional[str] = None       # a regex a channel's key must fully match to be kept
    groups: frozenset = frozenset()  # group-title values to keep; empty keeps every group


IPTV_US = 'https://iptv-org.github.io/iptv/countries/us.m3u'
# Free playlists listed by FMHY (rentry.co/IPTV-Playlists) that carry English news, network and sports channels.
PLAYLISTS = [Playlist('iptv-org', IPTV_US),
             Playlist('iptv-org', 'https://iptv-org.github.io/iptv/languages/eng.m3u'),
             Playlist('iptv-org', 'https://iptv-org.github.io/iptv/categories/sports.m3u'),
             Playlist('doms9', 'https://raw.githubusercontent.com/doms9/iptv/default/M3U8/TV.m3u8'),
             Playlist('Aria', 'https://raw.githubusercontent.com/aria-tv/aria/main/aria%2B/united_states.m3u'),
             # Legal free channels; most of the list is Italian, Polish and other national TV, so keep the English groups.
             Playlist('Free-TV', 'https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8',
                      groups=frozenset({'USA', 'UK', 'Canada', 'Australia', 'Ireland', 'News', 'Business', 'Weather'})),
             # Business channels, kept only for the regional feeds listed in ALTERNATES (the whole list is mostly foreign).
             Playlist('iptv-org', 'https://iptv-org.github.io/iptv/categories/business.m3u', r'cnbc (?:asia|europe|world|uk)')]
MAX_PLAYLIST = 4_000_000
ADULT = re.compile(r'18\+|\bxxx\b|\badult\b|\bporn', re.I)

# Shown first, in this order: sports, then news and the networks. Each name lists the spellings providers use.
FEATURED = [
    ('ESPN', ('espn', 'espn usa')),
    ('ESPN2', ('espn2', 'espn 2', 'espn2 usa')),
    ('FS1', ('fs1', 'fox sports 1', 'fox sports 1 usa')),
    ('TNT', ('tnt', 'tnt usa')),
    ('NFL RedZone', ('nfl redzone', 'nfl redzone main', 'nfl red zone', 'redzone')),
    ('NFL Network', ('nfl network',)),
    ('CNN', ('cnn', 'cnn usa')),
    ('CNBC', ('cnbc', 'cnbc usa')),
    ('MS NOW', ('ms now', 'msnbc')),
    ('Fox News', ('fox news', 'fox news channel')),
    ('Fox Business', ('fox business', 'fox business network')),
    ('Bloomberg TV', ('bloomberg tv', 'bloomberg')),
    ('ABC', ('abc', 'abc usa')),
    ('CBS', ('cbs', 'cbs usa')),
    ('NBC', ('nbc', 'nbc usa')),
    ('FOX', ('fox', 'fox usa')),
    ('ABC News Live', ('abc news live', 'abc news live 1')),
    ('CBS News 24/7', ('cbs news 24/7', 'cbs news')),
    ('NBC News NOW', ('nbc news now',)),
    ('LiveNOW from FOX', ('livenow from fox',)),
    ('Fox Weather', ('fox weather', 'fox weather channel')),
    ('The Weather Channel', ('the weather channel', 'weather channel')),
    ('C-SPAN', ('c-span', 'cspan', 'c span 1')),
]
# Free US feeds of these networks come and go; their international feeds play, in English, and fill in.
# The source label names the feed so people can tell it from the US channel.
ALTERNATES = {'CNBC': ('cnbc world', 'cnbc uk', 'cnbc europe', 'cnbc asia')}


@dataclass(frozen=True)
class Source:
    provider: str
    label: str
    url: str
    kind: str                      # 'direct' plays as is; 'candidate' is a player page; 'file'/'asset' is an episode
    headers: tuple = ()            # (name, value) pairs required by the stream
    referer: str = ''
    subs: str = ''                 # subtitle path or hosted asset URL kept beside an episode


@dataclass
class Channel:
    name: str
    sources: list = field(default_factory=list)
    featured: bool = False
    group: str = 'live'            # 'shows' for episodes, 'live' for live channels


@functools.lru_cache(maxsize=32768)
def key(name):
    """Normalize a provider's channel name for matching: drop quality, region tags and punctuation.
    Cached: filters and search ask for every channel's key on each keystroke and redraw."""
    name = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', name.casefold())
    name = re.sub(r'\b(?:hd|fhd|sd|uhd|4k|east|feed)\b', ' ', name)
    return ' '.join(re.sub(r'[^a-z0-9/+&-]+', ' ', name).split())


def iptv_channels(text, provider='iptv-org', only=None, groups=frozenset()):
    """Parse an M3U playlist into direct sources, keeping per-stream referer and user agent.
    `only` is a regex that a channel's key must fully match to be kept; `groups`, when given,
    the group-title values to keep."""
    out, info, options = [], None, {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF:'):
            info, options = line, {}
        elif line.startswith('#EXTVLCOPT:') and '=' in line:
            name, value = line[11:].split('=', 1)
            options[name.strip().lower()] = value.strip()
        elif line and not line.startswith('#') and info:
            title = info.rsplit(',', 1)[-1].strip()
            # Aria marks streams its own checks found dead; Free-TV marks YouTube pages, which are not streams, with Ⓨ.
            dead = 'tvg-status="not-working"' in info or 'Ⓨ' in title
            group = re.search(r'group-title="([^"]*)"', info)
            wanted = ((not only or re.fullmatch(only, key(re.sub(r'\s*\(\d{3,4}p\)', '', title))))
                      and (not groups or bool(group) and group.group(1) in groups))
            if title and wanted and not dead and not ADULT.search(title) and providers.public_url(line, any_port=True, resolve=False):
                headers = []
                if options.get('http-referrer'): headers.append(('Referer', options['http-referrer']))
                if options.get('http-user-agent'): headers.append(('User-Agent', options['http-user-agent']))
                # Playlists' quality labels are often wrong; checks measure the real resolution.
                geo = 'geo-blocked' in title.casefold() or 'Ⓖ' in title
                label = 'stream' + (' (may be US-only)' if geo else '')
                clean = re.sub(r'\s*\[[^\]]*\]|\s*\(\d{3,4}p\)|[\u24b6-\u24e9]', '', title).strip()
                out.append((clean, Source(provider, label, line, 'direct', tuple(headers))))
            info, options = None, {}
    return out


def fetch_text(url, timeout=15):
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': '*/*'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_PLAYLIST + 1)
    if len(data) > MAX_PLAYLIST: raise ValueError('Playlist too large')
    return data.decode('utf-8', 'replace')


def show_channels():
    """Episodes of series kept on disk, each its own row at the top of Live TV."""
    found = []
    for show in shows.catalog():
        for episode in show.sorted:
            label = 'episode, English subtitles' if episode.subtitle else 'episode'
            found.append(Channel(episode.label,
                                 [Source('shows', label, str(episode.path), 'file', subs=str(episode.subtitle or ''))],
                                 featured=True, group='shows'))
    return found


def hosted_channels():
    """Episodes uploaded with the hosted page. Their addresses exist only on that site."""
    return [Channel(episode.label,
                    [Source('shows', 'episode, English subtitles' if episode.subtitles else 'episode',
                            episode.url, 'asset', subs=episode.subtitles)],
                    featured=True, group='shows')
            for episode in shows.hosted_episodes()]


CACHE_TTL = 1800      # the directory on disk is served at once and refreshed after this
_STATE = {'channels': None, 'when': 0.0, 'errors': [], 'done': None}
_LOCK = threading.Lock()


def cache_path():
    base = os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')
    return os.path.join(base, 'sports-live', 'channels.json')


def _save(channels):
    rows = [{'name': channel.name, 'featured': channel.featured, 'group': channel.group,
             'sources': [{'provider': source.provider, 'label': source.label, 'url': source.url,
                          'kind': source.kind, 'headers': [list(header) for header in source.headers],
                          'referer': source.referer, 'subs': source.subs} for source in channel.sources]}
            for channel in channels if channel.group != 'shows']
    path = cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = path + '.tmp'
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle: json.dump({'channels': rows}, handle)
        os.replace(temporary, path)
    except OSError:
        pass


def _load():
    try:
        with open(cache_path(), encoding='utf-8') as handle: rows = json.load(handle).get('channels', [])
        channels = [Channel(row['name'],
                            [Source(item['provider'], item['label'], item['url'], item['kind'],
                                    tuple(tuple(header) for header in item.get('headers', ())),
                                    item.get('referer', ''), item.get('subs', '')) for item in row['sources']],
                            bool(row.get('featured')), row.get('group', 'live'))
                    for row in rows]
        return channels or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def directory():
    """Fetch every playlist afresh and keep the result for fast_directory."""
    def playlist(entry): return iptv_channels(fetch_text(entry.url), entry.provider, entry.only, entry.groups)
    found, errors = [], []
    with concurrent.futures.ThreadPoolExecutor(len(PLAYLISTS)) as pool:
        jobs = [(entry.provider, pool.submit(playlist, entry)) for entry in PLAYLISTS]
        for name, future in jobs:
            try: found.extend(future.result())
            except Exception as exc: errors.append(f'{name}: {type(exc).__name__}')  # noqa: BLE001
    live = group(found)
    with _LOCK: _STATE.update(channels=live, when=time.monotonic(), errors=errors)
    _save(live)
    return show_channels() + live, errors


def _refresh():
    with _LOCK:
        if _STATE['done'] is not None and not _STATE['done'].is_set(): return
        done = _STATE['done'] = threading.Event()
    def work():
        try: directory()
        finally: done.set()
    threading.Thread(target=work, daemon=True).start()


def fast_directory():
    """Return (channels, errors) without waiting on the network when a copy is known.

    A stale copy is served while a background refresh fetches the playlists, so
    opening Live TV is instant; the first run with no cache waits for one fetch.
    """
    with _LOCK:
        channels, when, errors, done = _STATE['channels'], _STATE['when'], list(_STATE['errors']), _STATE['done']
        stale = channels is None or time.monotonic() - when > CACHE_TTL
    if channels is None:
        channels = _load()
        if channels is not None:
            with _LOCK: _STATE.update(channels=channels, when=time.monotonic())
    if channels is None:
        if done is not None and not done.is_set(): done.wait(10)
        with _LOCK: channels, errors = _STATE['channels'], list(_STATE['errors'])
        if channels is None: channels, errors = directory()
    elif stale:
        _refresh()
    return show_channels() + channels, errors


def warm():
    """Start a background refresh so the first page load finds the directory."""
    with _LOCK:
        if _STATE['channels'] is not None and time.monotonic() - _STATE['when'] <= CACHE_TTL: return
        done = _STATE['done']
        if done is not None and not done.is_set(): return
    _refresh()


def group(found):
    by_key = {}
    for name, source in found:
        channel = by_key.setdefault(key(name), Channel(name))
        if source not in channel.sources: channel.sources.append(source)
    featured = []
    for title, spellings in FEATURED:
        merged = Channel(title, featured=True)
        for spelling in spellings:
            for source in by_key.pop(key(spelling), Channel('')).sources:
                if source not in merged.sources: merged.sources.append(source)
        for spelling in ALTERNATES.get(title, ()):
            other = by_key.pop(key(spelling), Channel(''))
            for source in other.sources:
                if any(known.url == source.url for known in merged.sources): continue  # same stream under another name
                merged.sources.append(replace(source, label=f'{source.label} ({other.name} feed)'))
        if merged.sources: featured.append(merged)
    for channel in featured:
        # Direct streams start faster; player pages are backups. Checks then order by measured resolution.
        channel.sources.sort(key=lambda source: source.kind != 'direct')
    rest = sorted(by_key.values(), key=lambda channel: channel.name.casefold())
    return featured + rest


def matches(channel, query):
    query = key(query)
    return not query or all(word in key(channel.name) for word in query.split())
