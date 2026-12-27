"""TV shows: whole series kept on disk and listed in the TV section, with subtitles.

Episodes are ordinary media files named the way releases are, under one folder
(``SPORTS_SHOWS_DIR``, or ``shows`` in the user's data directory):

    All.the.Love.Our.Hearts.Carry.S01E01.Attraction.1080p.NF.WEB-DL.HEVC.mkv

A sidecar with the same stem but ``.vtt``, ``.srt`` or ``.ass`` is used for
subtitles; an ``.en`` language tag before the extension is used first when the
folder holds several languages. An optional ``titles.json`` beside the episodes
renames a series and its episodes, for example into the language it is in:

    {"shows": {"All The Love Our Hearts Carry": "جو بچے ہیں سنگ سمیٹ لو"},
     "episodes": {"S01E01": "کشش"}}

Nothing is fetched from the network: a series that is not on disk simply does
not appear, so a machine without the files still lists its live channels.

The web front end serves these files through ``/<token>/media/`` with byte
ranges, so ``resolve`` and ``of`` keep every path inside the one folder.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Optional

MEDIA = ('.mp4', '.m4v', '.mkv', '.webm', '.mov')
SUBTITLES = ('.vtt', '.srt', '.ass')
# ``S01E01``, ``s1.e1`` and ``S01.E01`` all name an episode; the rest of the name is the source's.
TAG = re.compile(r'[. _](?:S(?P<season>\d{1,2})[. _]?E(?P<number>\d{1,3}))(?![0-9])', re.I)
# Release noise after the episode title: stop the title at the first of these.
NOISE = re.compile(r'(?:1080p|2160p|720p|480p|web-?dl|webrip|web|nf|hevc|x265|x264|h ?264|aac|dd\+?[0-9.]*'
                   r'|ddp[0-9.]*|e?ac-?3|10bit|hdr|proper|repack|multi|complete|kin|9minus5in)', re.I)


def root() -> pathlib.Path:
    """The one folder episodes are read from."""
    configured = os.environ.get('SPORTS_SHOWS_DIR', '').strip()
    if configured: return pathlib.Path(configured).expanduser()
    data = os.environ.get('XDG_DATA_HOME', '').strip()
    base = pathlib.Path(data).expanduser() if data else pathlib.Path.home() / '.local' / 'share'
    return base / 'sports-cli' / 'shows'


@dataclass(frozen=True)
class Episode:
    show: str
    season: int
    number: int
    title: str
    path: pathlib.Path
    subtitle: Optional[pathlib.Path] = None

    @property
    def label(self) -> str:
        """How the TV list names the episode."""
        tag = f'S{self.season:02d}E{self.number:02d}'
        return f'{self.show} · {tag}' + (f' · {self.title}' if self.title else '')


@dataclass(frozen=True)
class HostedEpisode:
    show: str
    season: int
    number: int
    title: str
    url: str
    subtitles: str = ''

    @property
    def label(self) -> str:
        tag = f'S{self.season:02d}E{self.number:02d}'
        return f'{self.show} · {tag}' + (f' · {self.title}' if self.title else '')


@dataclass(frozen=True)
class Show:
    name: str
    episodes: list

    @property
    def sorted(self) -> list:
        return sorted(self.episodes, key=lambda episode: (episode.season, episode.number))


def parse(path: pathlib.Path):
    """(show, season, number, title) for one file name, or None when it names no episode."""
    stem = path.stem
    match = TAG.search(stem)
    if not match: return None
    show = re.sub(r'[._]+', ' ', stem[:match.start()]).strip(' -')
    rest = re.sub(r'[._]+', ' ', stem[match.end():]).strip(' -')
    words = []
    for word in rest.split():
        if NOISE.fullmatch(word.strip(' -')): break
        words.append(word)
    return show or 'TV show', int(match.group('season')), int(match.group('number')), ' '.join(words).strip(' -')


def _subtitles(folder: pathlib.Path) -> dict:
    """(season, number) -> best subtitle file, preferring WebVTT and an English tag.

    Matched by episode tag, since a subtitle is often named shorter than the video.
    """
    found = {}
    try: entries = list(folder.iterdir())
    except OSError: return found
    for entry in entries:
        if entry.suffix.lower() not in SUBTITLES or not entry.is_file(): continue
        match = TAG.search(entry.stem)
        if match is None: continue
        # ``.en`` before the extension marks the English track, which wins over other languages.
        english = bool(re.search(r'\.(?:en|eng)\.?', entry.stem, re.I)) or not re.search(r'\.[a-z]{2,3}\.?$', entry.stem)
        rank = (entry.suffix.lower() == '.vtt', english, entry.name)
        key = (int(match.group('season')), int(match.group('number')))
        if key not in found or rank > found[key][0]: found[key] = (rank, entry)
    return {key: item[1] for key, item in found.items()}


TITLES = 'titles.json'
# Episodes uploaded with the hosted page; only that page can serve them.
HOSTED_MANIFEST = pathlib.Path(__file__).resolve().parent / 'data' / 'hosted_shows.json'


def titles() -> dict:
    """Display names from ``titles.json``: ``show``/``shows`` names and ``episodes`` by tag."""
    try: data = json.loads((root() / TITLES).read_text(encoding='utf-8'))
    except (OSError, ValueError): return {}
    return data if isinstance(data, dict) else {}


def _display() -> tuple:
    """(show names by casefold, episode titles by tag), both possibly empty."""
    data = titles()
    names = {key.casefold(): value for key, value in (data.get('shows') or {}).items()}
    single = data.get('show')
    if isinstance(single, str) and single: names['*'] = single
    episodes = {key.upper(): value for key, value in (data.get('episodes') or {}).items()}
    return names, episodes


def _folder(folder: pathlib.Path) -> list:
    """Every episode in one folder, one file per episode, best playable file first."""
    subtitles = _subtitles(folder)
    best = {}
    try: names = sorted(folder.iterdir())
    except OSError: return []
    for entry in names:
        if entry.suffix.lower() not in MEDIA or not entry.is_file(): continue
        parsed = parse(entry)
        if parsed is None: continue
        show, season, number, title = parsed
        # Prefer MP4 for the browser, then the largest file, so a folder with both picks one.
        try: size = entry.stat().st_size
        except OSError: size = 0
        rank = (entry.suffix.lower() in ('.mp4', '.m4v'), size)
        key = (show, season, number)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, title, entry, subtitles.get((season, number)))
    return [(show, season, number, title, path, subtitle) for (show, season, number), (_, title, path, subtitle)
            in best.items()]


_cache = {}


def catalog() -> list:
    """Every series on disk, newest folder listing first; empty when nothing is there."""
    base = root()
    try:
        signature = tuple(sorted((entry.name, entry.stat().st_mtime_ns, entry.stat().st_size)
                                 for entry in base.rglob('*') if entry.suffix.lower() in MEDIA))
    except OSError: return []
    try: signature += (('titles.json', (base / TITLES).stat().st_mtime_ns),)
    except OSError: pass
    cached = _cache.get(str(base))
    if cached and cached[0] == signature: return [Show(name, episodes) for name, episodes in cached[1]]
    rows = []
    for folder in {path.parent for path in base.rglob('*') if path.suffix.lower() in MEDIA} | {base}:
        rows.extend(_folder(folder))
    names, episode_titles = _display()
    grouped = {}
    for show, season, number, title, path, subtitle in rows:
        renamed = episode_titles.get(f'S{season:02d}E{number:02d}') or episode_titles.get(f'{season}x{number:02d}')
        episode = Episode(show, season, number, renamed or title, path, subtitle)
        grouped.setdefault(show, []).append(episode)
    ordered = []
    for show, episodes in sorted(grouped.items(), key=lambda item: item[0].casefold()):
        display = names.get(show.casefold()) or names.get('*') or show
        ordered.append((display, tuple(sorted((replace(episode, show=display) for episode in episodes),
                                             key=lambda episode: (episode.season, episode.number)))))
    _cache[str(base)] = (signature, ordered)
    return [Show(name, list(episodes)) for name, episodes in ordered]


def episodes() -> list:
    """Every episode in catalog order."""
    return [episode for show in catalog() for episode in show.sorted]


def hosted_episodes() -> list:
    """Episodes served from hosted app assets declared in hosted_shows.json."""
    try:
        raw = json.loads(HOSTED_MANIFEST.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        show = str(item.get('show') or '').strip()
        url = str(item.get('url') or '').strip()
        if not show or not url.startswith('/__cursor/assets/'):
            continue
        try:
            season = int(item['season'])
            number = int(item['number'])
        except (KeyError, TypeError, ValueError):
            continue
        subtitles = str(item.get('subtitles') or '').strip()
        if subtitles and not subtitles.startswith('/__cursor/assets/'):
            subtitles = ''
        out.append(HostedEpisode(
            show=show,
            season=season,
            number=number,
            title=str(item.get('title') or '').strip(),
            url=url,
            subtitles=subtitles,
        ))
    out.sort(key=lambda ep: (ep.show.casefold(), ep.season, ep.number))
    return out


def relative(path) -> str:
    """A path inside the shows folder, relative and slash-separated, for the web link."""
    try: return pathlib.Path(path).resolve().relative_to(root().resolve()).as_posix()
    except (ValueError, OSError): return ''


def resolve(rel: str) -> Optional[pathlib.Path]:
    """The file a relative web path names, or None when it is missing or would escape the folder."""
    if not rel: return None
    try:
        target = (root() / pathlib.PurePosixPath(rel).as_posix()).resolve()
        target.relative_to(root().resolve())
    except (ValueError, OSError): return None
    return target if target.is_file() else None
