"""Web page for browsing games and TV channels and playing them in the browser.

Served from this computer, every request path starts with a secret token, so only people given the link
can use it. The hosted public page (`hosted_wsgi`) is the same page at / with no login, on a function host
that keeps nothing between requests. Streams play through /p/, which fetches each playlist and segment with
the headers the source needs (a browser cannot send Referer itself) and rewrites playlist links to come
back through the same proxy.
"""
from __future__ import annotations

import base64
import concurrent.futures
import datetime as dt
import gzip
import html
import ipaddress
import http.cookies
import hashlib
import hmac
import http.server
import itertools
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import zlib
from collections import OrderedDict
from http import HTTPStatus
from typing import NamedTuple

from . import (telemetry, app, appletv, checks, hosted_telemetry, hosteddb, ppv, providers, relay, remote, replays,
               shows, smart_search, tv, webauth)

PORT = 8765
TV_PORT_OFFSET = 1  # the home-network port that serves only TV links, next to the page's port
MIN_VISIBLE = app.MIN_VISIBLE_SOURCES
CHANNEL_TTL = 600
PROXY_LIMIT = 8000
TICKET_SECONDS = 6 * 3600  # a hosted playback address outlives a long game
MAX_TICKET_CHARS = 6000
TICKET_BYTES = 16384
ENOUGH_GOOD = 6     # smooth sources per broadcast side after which the rest are checked only when asked for
LIST_KEEPS = 900    # seconds a live source list is reused before its sources are looked up again
CHECK_BATCH = 6     # sources one api/check request looks at
HOSTED_CHECKS = 60  # sources of one listing the hosted page checks
TOKEN_TEXT = re.compile(r'[A-Za-z0-9_-]{8,128}')
URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')
COMPRESSIBLE_ROUTES = {'api/leagues', 'api/games', 'api/channels', 'api/sources', 'api/check', 'api/replays', 'api/search'}
# Lists that rarely change: the browser keeps its copy and asks only whether it is still current.
KEPT_ROUTES = {'api/leagues', 'api/channels', 'api/replay_leagues', 'api/replays'}
PUBLIC = 'public'
SESSION = 'session'
# No session: the path carries a random link to one stream, issued to a signed-in page for an AirPlay
# receiver, which fetches the stream itself and has no session cookie. Web.tv_stream checks it.
STREAM = 'stream'
TV_LINK_LIFETIME = 12 * 3600  # a link never outlives an evening
TV_LINK_IDLE = 3600           # and stops working an hour after its last use
TV_LINK_LIMIT = 64
TV_LINK_KEYS = 4000           # playlists and segments one link may reach, newest kept


class Route(NamedTuple):
    method: str
    path: str
    access: str
    kind: str


class Api(NamedTuple):
    name: str
    access: str
    handler: object


_API = (
    Api('api/leagues', SESSION, lambda web, query: web.leagues()),
    Api('api/games', SESSION, lambda web, query: web.game_list(query.get('league', 'nba'), query.get('day'))),
    Api('api/channels', SESSION, lambda web, query: web.channel_list()),
    Api('api/replay_leagues', SESSION, lambda web, query: web.replay_leagues()),
    Api('api/replays', SESSION, lambda web, query: web.replays_list(query.get('league', 'nba'))),
    Api('api/search', SESSION, lambda web, query: web.search(query.get('q', ''))),
    Api('api/sources', SESSION, lambda web, query: web.sources_payload(query)),
    Api('api/check', SESSION, lambda web, query: web.check_batch(query)),
    Api('api/play', SESSION, lambda web, query: web.logged_play(query)),
    Api('api/telemetry', SESSION, lambda web, query: web.client_event(query)),
    Api('api/app/view', SESSION, lambda web, query: web.screen().view()),
    Api('api/app/key', SESSION, lambda web, query: web.screen().key(query['k'], query.get('text'))),
    Api('api/app/exit', SESSION, lambda web, query: web.screen().exited(int(query.get('code', 0)))),
    Api('api/screens', SESSION, lambda web, query: {'screens': web.screen_list()}),
    Api('api/screen/pair', SESSION, lambda web, query: web.screen_pair(query)),
    Api('api/screen/play', SESSION, lambda web, query: web.screen_play(query)),
    Api('api/screen/stop', SESSION, lambda web, query: web.screen_stop(query)),
)
_API_HANDLERS = {api.name: api.handler for api in _API}
# The public hosted page is browse and play only: no terminal screens, no home-network screens, and its
# telemetry has its own routes (POST to record, GET for the owner's token).
_HOSTED_API = tuple(api for api in _API if not api.name.startswith(('api/app/', 'api/screen', 'api/telemetry')))
_HOSTED_HANDLERS = {api.name: api.handler for api in _HOSTED_API}


def password_routes(token):
    routes = [
        Route('GET', '/favicon.ico', PUBLIC, 'exact'),
        Route('GET', '/', PUBLIC, 'exact'),
        Route('GET', '/login', PUBLIC, 'exact'),
        Route('POST', '/login', PUBLIC, 'exact'),
        Route('POST', '/logout', SESSION, 'exact'),
        Route('GET', f'/{token}', SESSION, 'exact'),
        Route('GET', f'/{token}/', SESSION, 'exact'),
        Route('GET', f'/{token}/index.html', SESSION, 'exact'),
        Route('GET', f'/{token}/manifest.json', SESSION, 'exact'),
        Route('GET', f'/{token}/tv-compat.js', SESSION, 'exact'),
        Route('GET', f'/{token}/p/', SESSION, 'prefix'),
        Route('GET', f'/{token}/tv/', STREAM, 'prefix'),
        Route('GET', f'/{token}/media/', SESSION, 'prefix'),
    ]
    routes.extend(Route('GET', f'/{token}/{api.name}', api.access, 'exact') for api in _API)
    return routes


def hosted_routes(token):
    """Public hosted page: the app is at / and also under /{token}/ for bookmarks."""
    prefixes = ['']
    if token:
        prefixes.append(f'/{token}')
    routes = [Route('GET', '/favicon.ico', PUBLIC, 'exact')]
    for prefix in prefixes:
        routes.extend([
            Route('GET', prefix or '/', PUBLIC, 'exact'),
            Route('GET', f'{prefix}/', PUBLIC, 'exact'),
            Route('GET', f'{prefix}/index.html', PUBLIC, 'exact'),
            Route('GET', f'{prefix}/manifest.json', PUBLIC, 'exact'),
            Route('GET', f'{prefix}/p/', PUBLIC, 'prefix'),
        ])
        routes.extend(Route('GET', f'{prefix}/{api.name}', PUBLIC, 'exact') for api in _HOSTED_API)
        routes.append(Route('GET', f'{prefix}/api/telemetry', PUBLIC, 'exact'))
        routes.append(Route('POST', f'{prefix}/api/telemetry', PUBLIC, 'exact'))
    return routes


def route_access(method, path, token, *, public_host=False):
    for route_method, route_path, access, kind in (hosted_routes if public_host else password_routes)(token):
        if method != route_method:
            continue
        if kind == 'exact' and path == route_path:
            return access
        if kind == 'prefix' and path.startswith(route_path):
            return access
    return None


def csrf_ok(headers):
    """State-changing requests must be same-origin. Never compare Origin to Host: the host header is the provider's."""
    site = (headers.get('Sec-Fetch-Site') or '').strip().lower()
    if site in ('same-origin', 'none'):
        return True
    if site:
        return False
    origin = (headers.get('Origin') or '').strip()
    return bool(origin) and origin.lower() != 'null'


def _seal_key(secret, label):
    return hashlib.sha256(label + secret.encode()).digest()


def _keystream(key, nonce, size):
    blocks, counter = [], 0
    while sum(len(block) for block in blocks) < size:
        blocks.append(hmac.new(key, nonce + counter.to_bytes(4, 'big'), hashlib.sha256).digest())
        counter += 1
    return b''.join(blocks)[:size]


def _inflate(data):
    stream = zlib.decompressobj()
    plain = stream.decompress(data, TICKET_BYTES)
    if stream.unconsumed_tail or stream.unused_data:
        raise ValueError('bad ticket')
    return plain


def seal_proxy(url, headers, secret, exp):
    """A playback address any host instance can open, without the upstream URL appearing in the path.

    The same stream piece and expiry always give the same address: Apple's player stops when a live playlist
    lists a segment it already has under a new address, and a repeated address can come from the browser's cache.
    """
    payload = json.dumps({'u': url, 'h': headers, 'e': exp}, separators=(',', ':'), sort_keys=True).encode()
    compressed = zlib.compress(payload, 9)
    key = _seal_key(secret, b'sports-proxy\0')
    nonce = hmac.new(key, b'\x02' + payload, hashlib.sha256).digest()[:16]
    cipher = bytes(left ^ right for left, right in zip(compressed, _keystream(key, nonce, len(compressed))))
    mac = hmac.new(key, b'\x01' + nonce + cipher, hashlib.sha256).digest()
    ticket = base64.urlsafe_b64encode(nonce + mac + cipher).decode().rstrip('=')
    if len(ticket) > MAX_TICKET_CHARS:
        raise ValueError('stream address is too long to proxy')
    return ticket


def open_proxy(ticket, secret, now):
    """(url, headers, expiry) of a ticket this server sealed; ValueError for any other."""
    try:
        raw = base64.urlsafe_b64decode(ticket + '=' * (-len(ticket) % 4))
    except (ValueError, TypeError):
        raise ValueError('bad ticket')
    if len(raw) < 48:
        raise ValueError('bad ticket')
    nonce, mac, cipher = raw[:16], raw[16:48], raw[48:]
    key = _seal_key(secret, b'sports-proxy\0')
    want = hmac.new(key, b'\x01' + nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, want):
        raise ValueError('bad ticket')
    try:
        data = json.loads(_inflate(bytes(left ^ right for left, right in zip(cipher, _keystream(key, nonce, len(cipher))))))
    except (zlib.error, ValueError, TypeError):
        raise ValueError('bad ticket')
    if not isinstance(data, dict):
        raise ValueError('bad ticket')
    exp, url, headers = data.get('e'), data.get('u'), data.get('h')
    if not isinstance(exp, int) or isinstance(exp, bool) or exp < now:
        raise ValueError('expired')
    if not isinstance(url, str) or not isinstance(headers, dict):
        raise ValueError('bad ticket')
    if not all(isinstance(name, str) and isinstance(value, str) for name, value in headers.items()):
        raise ValueError('bad ticket')
    return url, headers, exp


class Listing:
    """The sources for one game or channel and their background check results."""
    def __init__(self, feeds, live=True):
        self.feeds, self.live = feeds, live
        self.checks = {}  # index -> ('checking' | 'OK' | 'n/a' | 'Failed' | 'HTTP n', height, speed)
        self.revision = secrets.token_hex(8)
        self.made = time.monotonic()
        self.hosted = False
        self.loading = False           # providers are still answering; their sources are added at the end
        self.found = threading.Event()  # something to show, or nothing more is coming
        self.check_all = False         # the viewer asked for every source, not only enough good ones
        self.lock = threading.RLock()
        self.version, self.sent = 0, {}  # index -> (row, version when it last changed)

    def tied(self, index):
        """Hosted page: a player page's stream address often works only from the network address that asked for it
        (HTTP 410 from any other), and the function host uses several. PPV and plain addresses work from all."""
        return self.hosted and self.feeds[index].kind not in ('ppv', 'direct', 'asset')

    def key(self, index):
        """A source's own name, which holds when another list (or another hosted instance) orders sources differently."""
        return checks.key(self.feeds[index])[:12]

    def share(self):
        """The hosted page: the next request may reach another instance, so name the list by its contents."""
        self.hosted = True
        self.revision = hashlib.sha256('\n'.join(checks.key(feed) for feed in self.feeds).encode()).hexdigest()[:16]

    def index_of(self, query):
        """The source a request names: by position in this list, or by key when it was chosen from another one."""
        index = int(query['i'])
        if query.get('revision', self.revision) == self.revision: return index
        wanted = query.get('key')
        for i in range(len(self.feeds)):
            if wanted and self.key(i) == wanted: return i
        raise ValueError('The source list changed. Refresh it and choose a source again.')

    def add(self, feeds):
        """Append sources not listed yet, so the ones on screen keep their index. Returns the new indices."""
        with self.lock:
            present = {id(feed) for feed in self.feeds}
            merged = app.same_stream_once(self.feeds + [f for f in feeds if id(f) not in present and f.kind != 'web'])
            start = len(self.feeds)
            self.feeds.extend(merged[start:])
            return range(start, len(self.feeds))

    def failed(self, index):
        return app.failed_source_check(self.checks.get(index, (None,))[0])

    def rows(self):
        checks = self.checks.copy()
        default = (None, None, None)
        failed = [i for i in range(len(self.feeds)) if app.failed_source_check(checks.get(i, default)[0])]
        minimum_failed = max(0, MIN_VISIBLE - (len(self.feeds) - len(failed)))
        hidden = set(failed[minimum_failed:])
        def rank(i):
            group, *rest = app.source_rank(self.feeds[i], *checks.get(i, default))
            return group, self.tied(i), *rest
        order = sorted(range(len(self.feeds)), key=rank)
        rows = []
        for index in order:
            feed = self.feeds[index]
            status, height, speed = checks.get(index, default)
            display = app.describe_feed(feed, {'height': height, 'speed': speed}, status)
            rows.append({'i': index, 'name': display.name, 'side': display.side, 'quality': display.quality,
                         'status': display.check, 'detail': display.detail, 'failed': app.failed_source_check(status),
                         'hidden': index in hidden, 'ok': status == 'OK', 'checking': status == 'checking',
                         'key': self.key(index)})
        return rows

    def payload(self, since=0):
        """The rows that changed after version `since` (all of them for 0), and the best-first order of them all."""
        rows = self.rows()
        with self.lock:
            stamp = self.version + 1
            for row in rows:
                if self.sent.get(row['i'], (None,))[0] != row:
                    self.sent[row['i']] = (row, stamp); self.version = stamp
            changed = [row for row in rows if self.sent[row['i']][1] > since]
            return {'sources': changed, 'best': [row['i'] for row in rows], 'revision': self.revision,
                    'version': self.version, 'loading': self.loading}


class Web:
    tv_origin = None    # this computer on the home network, which a TV can reach when a stream is AirPlayed
    tv_links_on = False  # password mode: hand the TV a random link to the stream instead
    tv_lan_origin = None  # password mode: the home-network listener that serves only those links
    screens = None       # appletv.Screens once a screen is asked for
    tv_server = None     # the home-network listener behind tv_lan_origin

    # Screens on the home network (Apple TV and other AirPlay receivers) -------------------------------
    def _screens(self):
        if not appletv.available():
            raise RuntimeError('Playing on a TV from here needs the pyatv package: run pip install pyatv.')
        with self.lock:
            if self.screens is None: self.screens = appletv.Screens()
            return self.screens

    def screen_list(self):
        if not appletv.available(): return []
        return self._screens().list()

    def screen_pair(self, query):
        screens = self._screens()
        if query.get('code'):
            screens.pair_finish(query['screen'], query['code'])
            return {'paired': True}
        screens.pair_start(query['screen'])
        return {'code_shown': True}

    def screen_url(self, url, subtitles=''):
        """The address a screen on the home network plays for one of this page's streams."""
        url = str(url or '')
        if not (url.startswith(f'/{self.token}/p/') or url.startswith(f'/{self.token}/media/')):
            raise ValueError('play something on this page first')
        if url.startswith(f'/{self.token}/p/'):
            with self.lock:
                if url[len(f'/{self.token}/p/'):].split('.')[0] not in self.proxied:
                    raise KeyError('stream expired; choose the source again')
        if self.tv_origin: return self.tv_origin + url
        if not (self.tv_links_on and self.tv_lan_origin):
            raise RuntimeError('This computer is not reachable from the home network.')
        tv = self.with_tv_url({'url': url, 'subtitles': subtitles}).get('tv_url', '')
        return self.tv_lan_origin + tv

    def screen_play(self, query):
        target = self.screen_url(query.get('url'), query.get('subtitles', ''))
        try: at = max(0.0, float(query.get('at') or 0))
        except ValueError: at = 0.0
        self._screens().play(query['screen'], target, title=query.get('title', ''), position=at)
        return {'playing': True}

    def screen_stop(self, query):
        if self.screens: self.screens.stop(query['screen'])
        return {'stopped': True}

    def with_tv_url(self, data):
        """Add an address an AirPlay receiver can play. It fetches the stream itself: without a password it
        needs the home-network address (it cannot reach a Tailscale name or localhost); with one it has no
        session cookie, so it gets a random link to this stream alone."""
        url = str(data.get('url', ''))
        if self.tv_origin and url.startswith('/'):
            data['tv_url'] = self.tv_origin + url
        elif self.tv_links_on and url.startswith(f'/{self.token}/p/'):
            name = url[len(f'/{self.token}/p/'):]
            data['tv_url'] = f'/{self.token}/tv/{self.issue_tv_link(key=name.split(".")[0])}/{name}'
        elif self.tv_links_on and url.startswith(f'/{self.token}/media/'):
            # An episode on disk: the link covers that file and its subtitles, nothing else in the folder.
            files = [urllib.parse.unquote(u[len(f'/{self.token}/media/'):]) for u in (url, data.get('subtitles') or '')
                     if u.startswith(f'/{self.token}/media/')]
            data['tv_url'] = f'/{self.token}/tv/{self.issue_tv_link(media=files)}/media/{url[len(f"/{self.token}/media/"):]}'
        return data

    def issue_tv_link(self, key=None, media=()):
        link = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.lock:
            self.tv_links[link] = {'keys': OrderedDict([(key, None)] if key else []), 'media': frozenset(media),
                                   'made': now, 'used': now}
            while len(self.tv_links) > TV_LINK_LIMIT: self.tv_links.popitem(last=False)
        if media: self.save_tv_links()
        return link

    @staticmethod
    def tv_links_file():
        return app.CONFIG.with_name('tv-links.json')

    def save_tv_links(self):
        """Keep episode links on disk, so a TV playing one carries on after this server restarts (a live
        stream's link cannot: its source is resolved again). Owner-only, like the config."""
        if not self.tv_links_on: return
        now, wall = time.monotonic(), time.time()
        with self.lock:
            kept = {link: {'media': sorted(entry['media']), 'made': wall - (now - entry['made'])}
                    for link, entry in self.tv_links.items()
                    if entry['media'] and now - entry['made'] < TV_LINK_LIFETIME}
        path = self.tv_links_file()
        try:
            temporary = path.with_suffix('.tmp')
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as out: json.dump(kept, out)
            os.replace(temporary, path)
        except OSError:
            pass

    def restore_tv_links(self):
        """Episode links saved by an earlier run of this server, still within their lifetime."""
        try: saved = json.loads(self.tv_links_file().read_text())
        except (OSError, ValueError): return 0
        now, wall, restored = time.monotonic(), time.time(), 0
        with self.lock:
            for link, entry in (saved.items() if isinstance(saved, dict) else ()):
                try: age, media = wall - float(entry['made']), frozenset(str(m) for m in entry['media'])
                except (KeyError, TypeError, ValueError): continue
                if 0 <= age < TV_LINK_LIFETIME and media and link not in self.tv_links:
                    # Idle time starts again now: the TV may have been waiting out the restart.
                    self.tv_links[link] = {'keys': OrderedDict(), 'media': media, 'made': now - age, 'used': now}
                    restored += 1
        if restored: telemetry.event('tv_link_restored', count=restored)
        return restored

    def _tv_link(self, link, covers):
        """The live link entry when it covers what was asked for; LookupError otherwise."""
        now = time.monotonic()
        with self.lock:
            entry = self.tv_links.get(link)
            if (entry is None or not covers(entry) or now - entry['made'] > TV_LINK_LIFETIME
                    or now - entry['used'] > TV_LINK_IDLE):
                why = ('unknown' if entry is None else 'not covered' if not covers(entry)
                       else 'expired' if now - entry['made'] > TV_LINK_LIFETIME else 'idle')
                telemetry.event('tv_link', ok=False, why=why)
                raise LookupError('no such stream')
            if not entry.get('reported'):
                entry['reported'] = True
                telemetry.event('tv_link', ok=True, media=bool(entry.get('media')), after=now - entry['made'])
            entry['used'] = now
            return entry

    def logged_play(self, query):
        """api/play, recorded: which source, how long resolving took, and whether it worked."""
        started = time.monotonic()
        fields = {'league': query.get('league'), 'target': next((k for k in ('game', 'channel', 'replay', 'show') if k in query), None),
                  'auto': query.get('i') == 'auto', 'cap': query.get('cap'), 'backup': query.get('backup') != '0', 'recover': query.get('recover') == '1'}
        try:
            data = self.with_tv_url(self.play(query))
        except Exception as exc:
            telemetry.event('web_play', ok=False, error=str(exc), seconds=time.monotonic() - started, **fields)
            raise
        telemetry.event('web_play', ok=True, seconds=time.monotonic() - started, note=data.get('note', ''),
                        source=self.source_name(query, data), height=data.get('height'),
                        relayed='/p/' in str(data.get('url', '')), **fields)
        return data

    def source_name(self, query, data):
        try:
            feed = self.listing({k: v for k, v in query.items() if k != 'refresh'}).feeds[int(data.get('i', query.get('i')))]
            return f'{feed.source} {feed.label}'
        except Exception:  # noqa: BLE001 - only a name for the record
            return None

    def client_event(self, query):
        """What the page's player reports (errors, stalls, start time), at most a few a minute."""
        now = time.monotonic()
        with self.lock:
            self.client_events = [t for t in getattr(self, 'client_events', []) if now - t < 60][-119:] + [now]
            if len(self.client_events) > 120: return {'ok': False}
        try: data = json.loads(str(query.get('e', ''))[:3000])
        except ValueError: return {'ok': False}
        if not isinstance(data, dict): return {'ok': False}
        kind = str(data.pop('kind', ''))
        if not re.fullmatch(r'client_[a-z_]{1,30}', kind): return {'ok': False}
        telemetry.event(kind, **{str(k)[:40]: v for k, v in data.items()})
        return {'ok': True}

    def tv_media(self, rest):
        """The episode file (or its subtitles) a TV link covers, as a media-folder path; LookupError otherwise."""
        link, _, name = rest.partition('/')
        if not name.startswith('media/'): raise LookupError('no such stream')
        rel = urllib.parse.unquote(name[len('media/'):])
        self._tv_link(link, lambda entry: rel in entry['media'])
        return rel

    def tv_stream(self, rest):
        """Serve one playlist or segment through a TV link; LookupError when the link does not cover it."""
        link, _, name = rest.partition('/')
        key = name.split('.')[0]
        keys = self._tv_link(link, lambda entry: key in entry['keys'])['keys']
        def reached(child):
            with self.lock:
                keys[child] = None; keys.move_to_end(child)
                while len(keys) > TV_LINK_KEYS: keys.popitem(last=False)
        return self.proxy(key, prefix=f'/{self.token}/tv/{link}/', reached=reached)

    # The hosted page: the function host may answer each request from a different instance, so nothing is kept
    # only in memory. Games, replays and check results go through `store`, and playback addresses are sealed tickets.
    stateless = False
    public_host = False
    proxy_secret = ''
    store = None

    def __init__(self, config, token, *, stateless=False, proxy_secret='', store=None, public_host=False):
        self.token, self.config = token, config
        self.stateless, self.proxy_secret, self.store, self.public_host = stateless, proxy_secret, store, public_host
        self.hosted_events = hosted_telemetry.RateLimiter(max_events=10, window_seconds=10.0)
        self.player = app.App(None, config)
        self.lock = threading.Lock()
        self.listings, self.proxied = {}, OrderedDict()
        self.tv_links = OrderedDict()  # random link -> {'keys': OrderedDict of proxy keys, 'made', 'used'}
        self.games, self.channels = {}, (0, [])
        self.game_cache, self.game_threads, self.replay_cache = {}, {}, {}
        self.replay_games = OrderedDict()
        self.team_index = None
        self.checks = concurrent.futures.ThreadPoolExecutor(8)
        self.provider_record = {}  # provider -> (checks passed, checks failed) since this server started
        self.remote = None

    def screen(self):
        """The terminal app's screens for the OpenTUI front end, started on its first request."""
        if self.public_host: raise RuntimeError('the public page has no remote screens')
        with self.lock:
            if self.remote is None: self.remote = remote.Remote(self.config)
            return self.remote

    # Shared state of the hosted page

    def remember_games(self, league, games):
        with self.lock: self.games.update({(league, game.id): game for game in games})
        if self.store is not None:
            for game in games: self.store.put_game(league, game)

    def find_game(self, league, game_id):
        with self.lock: game = self.games.get((league, game_id))
        if game is None and self.store is not None:
            game = self.store.get_game(league, game_id)
            if game is not None:
                with self.lock: self.games[(league, game_id)] = game
        return game

    def remember_replay(self, replay_id, game):
        with self.lock:
            self.replay_games[replay_id] = game
            self.replay_games.move_to_end(replay_id)
            while len(self.replay_games) > 250: self.replay_games.popitem(last=False)
        if self.store is not None: self.store.put_replay(replay_id, game)

    def find_replay(self, replay_id):
        with self.lock: game = self.replay_games.get(replay_id)
        if game is None and self.store is not None:
            game = self.store.get_replay(replay_id)
            if game is not None:
                with self.lock: self.replay_games[replay_id] = game
        return game

    def hosted_store(self):
        return self.store if self.store is not None else hosteddb.Store()

    def hosted_event(self, event, *, url='', **fields):
        """Record a playback problem the hosted server saw, without addresses or tokens."""
        if not self.stateless: return
        with self.lock:
            if not self.hosted_events.allow(): return
        cleaned = hosted_telemetry.sanitize_event(
            {'session_id': 'server-proxy', 'event': event, 'source_hash': hosted_telemetry.source_hash(url), **fields}, source='server')
        if cleaned is None: return
        try: self.hosted_store().record_telemetry([cleaned])
        except Exception: pass  # noqa: BLE001 - a record must never stop playback

    # Directories

    def leagues(self):
        return [{'id': key, 'name': value[0]} for key, value in app.LEAGUES.items()]

    GAME_TTL = 20

    def _load_games(self, key, league, day):
        try: games = app.get_games(day, league)
        except Exception: games = (self.game_cache.get(key) or (0, []))[1]
        with self.lock:
            self.game_cache[key] = (time.monotonic(), games)
        self.remember_games(league, games)

    def games_for(self, league, day, wait=6.0):
        """A league's games for a day, from a short cache; one request does the ESPN fetch."""
        key = (league, day.isoformat())
        with self.lock:
            entry = self.game_cache.get(key)
            if entry and time.monotonic() - entry[0] < self.GAME_TTL: return entry[1]
            worker = self.game_threads.get(key)
            if worker is None or not worker.is_alive():
                worker = threading.Thread(target=self._load_games, args=(key, league, day), daemon=True)
                self.game_threads[key] = worker
                worker.start()
        worker.join(wait)
        with self.lock: entry = self.game_cache.get(key)
        return entry[1] if entry else []

    def game_list(self, league, day_str=None):
        try:
            day = dt.date.fromisoformat(day_str) if day_str else app.default_day()
        except ValueError:
            day = app.default_day()
        games = self.games_for(league, day)
        return [{'id': game.id, 'title': game.title, 'state': game.state,
                 'start': game.start.isoformat(), 'tv': ', '.join(game.broadcasts)} for game in games]

    def replay_leagues(self):
        return [{'id': key, 'name': value[0]} for key, value in app.LEAGUES.items() if replays.catalogs(key)]

    def replays_list(self, league):
        with self.lock:
            cached = self.replay_cache.get(league)
            if cached and time.monotonic() - cached[0] < 120: return cached[1]
        specs = replays.catalogs(league)
        if not specs:
            return []
        raw_items = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(specs)) as pool:
            for items in pool.map(lambda spec: replays.recent(spec, pages=1), specs):
                raw_items.extend(items)
        grouped = replays.games(raw_items, league)
        out = []
        for game in grouped:
            rid = hashlib.sha256(json.dumps(game.identity).encode()).hexdigest()[:16]
            self.remember_replay(rid, game)
            out.append({'id': rid, 'title': game.title, 'day': replays.day_heading(game.date),
                        'count': len(replays.listings_of(game))})
        with self.lock: self.replay_cache[league] = (time.monotonic(), out)
        return out

    def search(self, query_text):
        q = (query_text or '').strip()
        if not q:
            return {'games': [], 'channels': [], 'replays': []}
        with self.lock:
            if self.team_index is None:
                self.team_index = smart_search.default_index()
            index = self.team_index
        parsed = smart_search.parse_query(q)
        plan = smart_search.make_plan(index, parsed, limit=3)
        day = parsed.date or app.default_day()
        words = [w.lower() for w in q.split() if len(w) >= 2] or [q.lower()]

        def fetch_league(lg):
            return lg, self.games_for(lg, day, wait=1.2)

        games_out = []
        target_leagues = list(plan.leagues) or ['nba', 'nfl', 'nhl']
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(target_leagues)) as pool:
            for lg, games in pool.map(fetch_league, target_leagues):
                for g in games:
                    hay = f'{g.title} {" ".join(g.broadcasts)}'.lower()
                    if all(w in hay for w in words) or any(t.full.lower() in hay or t.nickname.lower() in hay for t in plan.teams):
                        games_out.append({'league': lg, 'id': g.id, 'title': g.title, 'state': g.state,
                                          'start': g.start.isoformat(), 'tv': ', '.join(g.broadcasts)})

        channels_out = [{'name': c.name, 'featured': c.featured, 'count': len(c.sources)}
                        for c in self.directory()
                        if all(w in c.name.lower() for w in words)][:40]

        replays_out = []
        replay_leagues = [lg for lg in (list(plan.leagues) or ['nba']) if replays.catalogs(lg)]
        if parsed.intent == 'replay' or len(q) >= 2:
            for lg in replay_leagues[:2]:
                try:
                    for item in self.replays_list(lg):
                        if all(w in item['title'].lower() for w in words):
                            replays_out.append({**item, 'league': lg})
                except Exception:
                    continue
        return {'games': games_out[:40], 'channels': channels_out, 'replays': replays_out[:40]}

    def directory(self):
        with self.lock: loaded, channels = self.channels
        if not channels or time.monotonic() - loaded > CHANNEL_TTL:
            # A function host stops background work between requests, so the hosted page waits for its own fetch.
            channels = tv.hosted_channels() + tv.directory()[0] if self.stateless else tv.fast_directory()[0]
            with self.lock: self.channels = (time.monotonic(), channels)
        return channels

    def channel_list(self):
        return [{'name': channel.name, 'featured': channel.featured, 'group': channel.group,
                 'count': len(channel.sources)}
                for channel in self.directory()]

    @staticmethod
    def listing_name(query):
        if 'channel' in query: return 'c:' + query['channel']
        if 'replay' in query: return 'r:' + query['replay']
        return f"g:{query['league']}:{query['game']}"

    def listing(self, query):
        name = self.listing_name(query)
        with self.lock: previous = self.listings.get(name)
        stale = previous and previous.live and time.monotonic() - previous.made > (120 if self.stateless else LIST_KEEPS)
        if previous and not stale and query.get('refresh') != '1': return previous
        live = True
        if name.startswith('c:'):
            channel = next((item for item in self.directory() if item.name == query['channel']), None)
            if channel is None: raise KeyError('channel not found; reload the channel list')
            live = channel.group != 'shows'
            feeds = []
            for source in channel.sources:
                metadata = {'referer': source.referer} if source.referer else {}
                if source.kind == 'file':
                    metadata['file'] = shows.relative(source.url)
                    metadata['subtitle'] = shows.relative(source.subs) if source.subs else ''
                elif source.kind == 'asset':
                    metadata['subtitle'] = source.subs
                feeds.append(app.Feed(source.provider, source.label, url=source.url, kind=source.kind,
                                      headers=dict(source.headers), metadata=metadata))
        elif name.startswith('r:'):
            live = False
            game = self.find_replay(query['replay'])
            if game is None: raise KeyError('unknown replay; reload the replay list')
            feeds, error = [], None
            for item in replays.listings_of(game):
                try:
                    servers = replays.servers(item)
                except (OSError, ValueError) as exc:
                    error = exc
                    continue
                for server in servers:
                    feeds.append(app.Feed(item.source, server.label, url=server.url, kind='candidate',
                                          note='replay server; resolved when selected',
                                          metadata={'referer': server.referer,
                                                    'provider': urllib.parse.urlsplit(server.url).hostname or ''}))
            if error is not None and not feeds:
                raise error
        else:
            game = self.find_game(query['league'], query['game'])
            if game is None:
                self.game_list(query['league'], query.get('day'))
                game = self.find_game(query['league'], query['game'])
            if game is None: raise KeyError('unknown game; reload the schedule')
            feeds = None
        found = Listing(feeds or [], live=live)
        if feeds is None and self.stateless:
            found.add(app.fetch_feeds(game, dict(self.config), timeout=2.5)[0])
        found.loading = feeds is None and not self.stateless
        if self.stateless: found.share()  # the page asks for its checks, a few per request
        with self.lock:
            current = self.listings.get(name)
            if current is not None and current is not previous: return current
            self.listings[name] = found
            if len(self.listings) > 40: self.listings.pop(next(iter(self.listings)))
        if found.loading:
            threading.Thread(target=self.discover, args=(name, found, game), daemon=True).start()
            found.found.wait(20)
        elif not self.stateless: self.start_checks(name, found, range(len(found.feeds)))
        return found

    def discover(self, name, found, game):
        """Add each provider's sources as it answers, so one slow provider does not hold up the others."""
        def arrived(feeds):
            self.start_checks(name, found, found.add(feeds))
            if found.feeds: found.found.set()
        try:
            feeds, _ = app.fetch_feeds(game, dict(self.config), arrived=arrived)
            arrived(feeds)
        finally:
            found.loading = False
            found.found.set()

    def start_checks(self, name, found, indices):
        """Queue checks: providers whose sources have been working first, then the sharpest."""
        if not found.live: return
        kinds = self.player.sampleable_kinds()
        with self.lock: records = dict(self.provider_record)
        def promise(index):
            feed = found.feeds[index]
            worked, failed = records.get(feed.source, (0, 0))
            return -round((worked + 1) / (worked + failed + 2), 1), -self.height_of(found, index)
        room = app.AUTO_CHECKS_PER_SCREEN - sum(1 for check in found.checks.values() if check[0] is not None)
        chosen = sorted((i for i in indices if found.feeds[i].kind in kinds and i not in found.checks), key=promise)[:max(0, room)]
        for i in chosen: found.checks[i] = ('checking', None, None)
        for i in chosen: self.checks.submit(self.check, name, found, i)

    @staticmethod
    def enough(found, index):
        """Whether this source's side already has plenty of smooth sources, so checking it only costs data."""
        if found.check_all: return False
        side = found.feeds[index].side
        good = sum(1 for i, (status, _, speed) in list(found.checks.items())
                   if status == 'OK' and app.smoothness(speed) < 2 and found.feeds[i].side == side)
        return good >= ENOUGH_GOOD

    def check(self, name, found, index):
        with self.lock:
            if self.listings.get(name) is not found or found.failed(index): return
        if self.enough(found, index):
            found.checks.pop(index, None); return
        checked = self.verdict(found.feeds[index])
        with self.lock:
            if not found.failed(index): found.checks[index] = checked
            if checked[0] != 'n/a':
                source, worked = found.feeds[index].source, checked[0] == 'OK'
                good, bad = self.provider_record.get(source, (0, 0))
                self.provider_record[source] = (good + worked, bad + (not worked))

    def verdict(self, feed):
        try:
            # A function host has no relay or helper to resolve through.
            result = app.quick_probe_feed(feed) if self.stateless else self.player.auto_probe(feed)
            return ('OK', result.get('height'), result.get('speed')) if result else ('n/a', None, None)
        except urllib.error.HTTPError as exc:
            return f'HTTP {exc.code}', None, None
        except Exception:  # noqa: BLE001 - providers fail in many ways
            return 'Failed', None, None

    def shared_checks(self, found):
        """Results other instances of the hosted page already have for these sources."""
        if self.store is None or not found.live: return
        keys = [checks.key(feed) for feed in found.feeds[:HOSTED_CHECKS]]
        known = self.store.get_checks(keys)
        for index, key in enumerate(keys):
            if key in known and not found.failed(index): found.checks[index] = known[key]

    NEWS_WAIT = 8  # seconds api/sources holds a follow-up request until a row changes

    def sources_payload(self, query):
        """All rows, or with `since` only the ones that changed after that version, held until there are some."""
        since = int(query['since']) if str(query.get('since', '')).isdigit() else 0
        found = self.listing(query)
        if self.stateless:
            self.shared_checks(found)
            return {**found.payload(), 'pending': self.unchecked(found)}
        if query.get('all') == '1' and not found.check_all:
            found.check_all = True
            self.start_checks(self.listing_name(query), found, range(len(found.feeds)))
        if query.get('revision') != found.revision: since = 0
        deadline = time.monotonic() + self.NEWS_WAIT
        while True:
            busy = found.loading or any(check[0] == 'checking' for check in list(found.checks.values()))
            payload = found.payload(since)
            if payload['sources'] or not busy or not since or time.monotonic() > deadline: return payload
            time.sleep(.2)

    def unchecked(self, found):
        """Sources the hosted page should ask api/check about, quickest kinds first."""
        order = {'ppv': 0, 'sf': 1, 'direct': 2, 'candidate': 3}
        if not found.live: return []
        waiting = [i for i, feed in enumerate(found.feeds[:HOSTED_CHECKS]) if feed.kind in order and i not in found.checks]
        return sorted(waiting, key=lambda i: (order[found.feeds[i].kind], i))

    def check_batch(self, query):
        """Check a few sources while the request waits: a function host has no background workers."""
        found = self.listing(query)
        wanted = [int(i) for i in str(query.get('indices', '')).split(',') if i.strip().isdigit()]
        batch = [i for i in dict.fromkeys(wanted) if i < len(found.feeds)][:CHECK_BATCH]
        self.check_now(found, batch)
        return {**found.payload(), 'checked': batch}

    def check_now(self, found, batch, timeout=12, until=None):
        """Check sources at once, keeping results as they come; `until(index)` ends the wait early, a second in."""
        if not batch: return
        started, done = time.monotonic(), set()
        pool = concurrent.futures.ThreadPoolExecutor(len(batch))
        try:
            work = {pool.submit(self.verdict, found.feeds[i]): i for i in batch}
            while len(done) < len(work) and time.monotonic() - started < timeout:
                for future in concurrent.futures.wait(set(work) - done, timeout=.2, return_when=concurrent.futures.FIRST_COMPLETED).done:
                    done.add(future); found.checks[work[future]] = future.result()
                if until and time.monotonic() - started > self.AUTO_SETTLE and any(until(work[f]) for f in done): break
        finally: pool.shutdown(wait=False, cancel_futures=True)
        if self.store is not None:
            fresh = {checks.key(found.feeds[work[future]]): future.result() for future in done if future.result()[0] != 'n/a'}
            if fresh: self.store.put_checks(fresh)

    # Playback

    AUTO_TRIES = 4    # sources one tap on Watch now goes through before it gives up
    AUTO_WAIT = 5     # seconds it waits for sources to pass their checks
    AUTO_SETTLE = 1   # ... or for a better one once a smooth HD source has passed
    REMOTE_CAP = 720  # Watch now's picture height through a tunnel: a home upload rarely carries more

    @staticmethod
    def height_of(found, index):
        """A source's measured or listed picture height; HD and SD labels count as 1080 and 480, 0 is unknown."""
        feed = found.feeds[index]
        height = found.checks.get(index, (None, None, None))[1] or app.listed_height(feed)
        label = re.search(r'(?:^|\|)\s*(F?HD|SD)\s*(?:\||$)', feed.label or '', re.I)
        return height or (0 if not label else 480 if label.group(1).upper() == 'SD' else 1080)

    def auto_order(self, found, side='', cap=0, skip=()):
        """Source indices to try for Watch now, best first. With a cap (the viewer's connection could not
        keep up), sources known to fit it lead, then unknown ones, then sharper ones."""
        def fits(index):
            height = self.height_of(found, index)
            return 0 if not cap or 0 < height <= cap else 1 if not height else 2
        indices = [i for i, feed in enumerate(found.feeds)
                   if not found.failed(i) and (not side or feed.side == side)]
        def rank(index):
            status, _, speed = found.checks.get(index, (None, None, None))
            return app.source_rank(found.feeds[index], status, self.height_of(found, index), speed)
        # When nothing fits, the lightest is the closest.
        return sorted(indices, key=lambda i: (i in skip, found.tied(i), fits(i), self.height_of(found, i) if fits(i) == 2 else 0, rank(i)))

    def play_auto(self, query):
        """One tap: play the best source, moving past any that will not open."""
        found = self.listing(query)
        side = str(query.get('side', '')).lower()
        cap = int(query.get('cap') or 0) or (self.REMOTE_CAP if self.tv_links_on else 0)
        skip = {int(i) for i in str(query.get('skip', '')).split(',') if i.isdigit()}
        def plenty(index):
            status, _, speed = found.checks.get(index, (None, None, None))
            return status == 'OK' and app.smoothness(speed) == 0 and self.height_of(found, index) >= (cap or 720)
        if self.stateless and found.live:
            self.shared_checks(found)
            first = self.auto_order(found, side, cap, skip)[:CHECK_BATCH]
            if not any(found.checks.get(i, (None,))[0] == 'OK' for i in first):
                self.check_now(found, [i for i in first if i not in found.checks], timeout=8, until=plenty)
        started = time.monotonic()
        deadline = started + self.AUTO_WAIT
        while time.monotonic() < deadline:
            order = self.auto_order(found, side, cap, skip)
            waiting = [self.height_of(found, i) for i in order if found.checks.get(i, (None,))[0] == 'checking']
            passed = [self.height_of(found, i) for i in order if found.checks.get(i, (None,))[0] == 'OK']
            # Good enough once nothing sharper (that would fit) is still being checked.
            if not waiting and not found.loading or passed and not any(max(passed) < h and (not cap or h <= cap) for h in waiting): break
            # A smooth HD picture now beats a slightly better one later.
            if time.monotonic() - started > self.AUTO_SETTLE and any(plenty(i) for i in order if i not in skip): break
            time.sleep(.1)
        error = None
        for index in self.auto_order(found, side, cap, skip)[:self.AUTO_TRIES]:
            try:
                data = self.play({**query, 'cap': str(cap or ''), 'i': str(index), 'revision': found.revision, 'recover': '0'})
            except Exception as exc:  # noqa: BLE001 - providers fail in many ways; the next source may work
                error = exc
                if not isinstance(exc, app.DependencyError): found.checks[index] = ('Failed', None, None)
                continue
            return {**data, 'i': index, 'revision': found.revision, 'height': self.height_of(found, index)}
        raise RuntimeError('No working source right now.' + (f' ({error})' if error else ''))

    def play(self, query):
        if query.get('i') == 'auto': return self.play_auto(query)
        found = self.listing(query)
        index = found.index_of(query)
        feed = found.feeds[index]
        if feed.kind == 'file':
            return self.local_session(feed)
        if feed.kind == 'asset':
            return {'url': feed.url, 'note': '', 'mpv': [], 'subtitles': feed.metadata.get('subtitle', '')}

        # The hosted page has no relay to merge a backup into; it only changes source when one fails.
        wanted = query.get('recover') == '1' if self.stateless else query.get('backup') != '0'
        backups = self.backups(found, index, limit=4, cap=int(query.get('cap') or 0)) if found.live and wanted else []
        pool = concurrent.futures.ThreadPoolExecutor(len(backups)) if backups else None
        pending = [(pool.submit(self.player.resolve_feed, found.feeds[i]), found.feeds[i]) for i in backups] if pool else []
        note, merged = '', False
        try:
            recovery = self.player.fallback_from_pending(pending, budget=6) if query.get('recover') == '1' else None
            try:
                url, headers = recovery.resolved if recovery else self.player.resolve_feed(feed)
                if self.stateless and not providers.public_url(url, any_port=True, require_dns=True):
                    raise RuntimeError('this source needs the page on your own computer')
            except app.DependencyError:
                raise
            except Exception as exc:
                found.checks[index] = ('Failed', None, None)
                self.hosted_event('play_server_error', url=feed.url, provider=feed.source, kind=feed.kind,
                                  data={'reason': str(exc) or type(exc).__name__})
                fallback = self.player.fallback_from_pending(pending)
                if fallback is None:
                    raise RuntimeError(f'Source unavailable: {exc}') from exc
                url, headers = fallback.resolved
                note = f'Fallback: {fallback.feed.source} after {feed.source} failed.'
            else:
                if recovery:
                    note = f'Reconnected with {recovery.feed.source}.'
                elif pending and not self.stateless:
                    primary_height = found.checks.get(index, (None, None, None))[1] or app.listed_height(feed)
                    backup_heights = {id(found.feeds[i]): found.checks.get(i, (None, None, None))[1] for i in backups}
                    alone = url
                    url, headers = self.player.merge_backup(
                        url, headers, pending, primary_height=primary_height, backup_heights=backup_heights)
                    merged = url != alone
                    note = self.player.stream_notes.pop(url, '').strip()
        finally:
            if pool: pool.shutdown(wait=False, cancel_futures=True)
        # The terminal front end starts mpv itself; give it the same cache, retry and stall options as the app.
        options = app.mpv_command('', cache=self.player.cache)[1:-2]
        data = {'url': self.register(url, headers, '.m3u8', allow_local=True), 'note': note, 'mpv': options}
        if merged: data['merged'] = True
        if self.public_host:
            data['meta'] = {'provider': feed.source, 'kind': feed.kind, 'source_hash': hosted_telemetry.source_hash(feed.url)}
        return data

    def local_session(self, feed):
        """An episode kept on disk: the page streams it through the media route, with its subtitles."""
        rel = feed.metadata.get('file') or ''
        if not rel or shows.resolve(rel) is None: raise KeyError('episode file not found; reload the TV list')
        subtitles = ''
        if feed.metadata.get('subtitle') and shows.resolve(feed.metadata['subtitle']) is not None:
            subtitles = f'/{self.token}/media/{urllib.parse.quote(feed.metadata["subtitle"])}'
        options = app.mpv_command('', cache=self.player.cache)[1:-2]
        return {'url': f'/{self.token}/media/{urllib.parse.quote(rel)}', 'note': '', 'mpv': options,
                'subtitles': subtitles}

    def backups(self, found, index, limit=2, cap=0):
        """Up to `limit` other working sources for the same broadcast side, never mixing home and away."""
        feed = found.feeds[index]
        options = [i for i, item in enumerate(found.feeds) if i != index and not found.failed(i) and item.url != feed.url
                   and (feed.side == 'unknown' or item.side in (feed.side, 'unknown'))
                   and (not cap or self.height_of(found, i) <= max(cap, self.height_of(found, index)))]
        options.sort(key=lambda i: app.backup_rank(found.feeds[i], feed, *found.checks.get(i, (None, None, None))))
        return options[:limit]

    def _local_relay(self, url):
        local = getattr(getattr(self, 'player', None), 'relay', None)
        return local if local is not None and url.startswith(local.base + '/') else None

    def _ppv_resolver(self, url):
        return relay.is_resolver_url(url, app.RESOLVER)

    def _local_target(self, url, *, allow_local=False):
        return allow_local and (self._local_relay(url) is not None or self._ppv_resolver(url))

    def _fetch_ppv(self, url, headers, timeout=20, limit=relay.MAX_SEGMENT):
        return relay.fetch_resolver(url, app.RESOLVER, headers, timeout, limit)

    def register(self, url, headers, suffix, *, allow_local=False, prefix=None, reached=None, expires=None):
        if not self._local_target(url, allow_local=allow_local):
            if not providers.public_url(url, any_port=True, require_dns=True):
                raise ValueError('non-public proxy target rejected')
        if self.stateless:
            ticket = seal_proxy(url, dict(headers or {}), self.proxy_secret, expires or int(time.time()) + TICKET_SECONDS)
            return f'{"/" if self.public_host else "/" + self.token + "/"}p/{ticket}{suffix}'
        key = hashlib.sha256(json.dumps([url, headers], sort_keys=True).encode()).hexdigest()[:32]
        with self.lock:
            self.proxied[key] = (url, dict(headers))
            self.proxied.move_to_end(key)
            while len(self.proxied) > PROXY_LIMIT:
                self.proxied.popitem(last=False)
        if reached is not None: reached(key)
        return f'{prefix or f"/{self.token}/p/"}{key}{suffix}'

    def proxy(self, key, prefix=None, reached=None):
        if self.stateless:
            # Everything a playlist lists expires with it, so its addresses stay the same at every refresh.
            try: url, headers, expires = open_proxy(key, self.proxy_secret, time.time())
            except ValueError: raise KeyError('stream expired; choose the source again') from None
        else:
            with self.lock:
                target = self.proxied.get(key)
                if not target: raise KeyError('stream expired; choose the source again')
                self.proxied.move_to_end(key)
            url, headers = target
            expires = None
        local = self._local_relay(url)
        if local is not None:
            data, kind = local.get(url[len(local.base):])
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True, prefix=prefix, reached=reached), 'application/vnd.apple.mpegurl'
            return data, kind
        if self._ppv_resolver(url):
            data = self._fetch_ppv(url, headers)
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True, prefix=prefix, reached=reached), 'application/vnd.apple.mpegurl'
            try: return relay.unwrap_segment(data), 'video/mp2t'
            except ValueError: return data, 'application/octet-stream'
        data = self.fetch_media(url, headers)
        if data.lstrip()[:7] == b'#EXTM3U':
            return self.rewrite(data.decode('utf8', 'replace'), url, headers, prefix=prefix, reached=reached, expires=expires), 'application/vnd.apple.mpegurl'
        try: return ppv.unwrap_segment(data), 'video/mp2t'
        except ValueError: return data, 'application/octet-stream'

    HEDGE_PLAYLIST, HEDGE_SEGMENT = 1.2, 2.5  # seconds before asking again; the page gives up on a stall after 12

    def hedged(self, fetch, url):
        """The first good answer. One request that hangs upstream must not stop the video, so a slow one is asked again."""
        wait = self.HEDGE_PLAYLIST if '.m3u8' in urllib.parse.urlsplit(url).path else self.HEDGE_SEGMENT
        answers = queue.Queue()
        def attempt():
            try: answers.put((fetch(), None))
            except Exception as exc: answers.put((None, exc))
        threading.Thread(target=attempt, daemon=True).start()
        try: data, error = answers.get(timeout=wait)
        except queue.Empty:
            threading.Thread(target=attempt, daemon=True).start()
            data, error = answers.get()
            if error: data, error = answers.get()
        if error: raise error
        return data

    def fetch_media(self, url, headers):
        """One upstream playlist or segment. PPV's servers, and some others, only answer a browser's TLS handshake."""
        started = time.monotonic()
        limit = 8 if '.m3u8' in urllib.parse.urlsplit(url).path else 15
        def problem(event, reason, status=None, **data):
            self.hosted_event(event, url=url, provider='ppv' if embedded else 'upstream', kind='ppv' if embedded else 'direct',
                              data={'reason': reason, 'http_status': status, 'elapsed_ms': int((time.monotonic() - started) * 1000), **data})
        embedded = ppv.available() and ppv.is_ppv_headers(headers)
        try:
            if embedded: return self.hedged(lambda: ppv.fetch(url, headers, timeout=limit), url)
            try: return self.hedged(lambda: relay._download(url, headers=headers, timeout=limit), url)
            except urllib.error.HTTPError as exc:
                if exc.code not in (403, 429, 503) or not ppv.available(): raise
                blocked = exc.code
            data = ppv.fetch(url, headers, timeout=limit)
            problem('proxy_fallback', f'HTTP {blocked}', blocked, tls_fallback=True, tls_fallback_ok=True)
            return data
        except Exception as exc:
            problem('proxy_error', str(exc) or type(exc).__name__, getattr(exc, 'code', None))
            raise

    def rewrite(self, text, base, headers, *, allow_local=False, prefix=None, reached=None, expires=None):
        def link(uri, line):
            target = urllib.parse.urljoin(base, uri.strip())
            playlist = '.m3u8' in urllib.parse.urlsplit(target).path or line.startswith('#EXT-X-STREAM-INF') \
                or line.startswith('#EXT-X-I-FRAME') or line.startswith('#EXT-X-MEDIA')
            return self.register(target, headers, '.m3u8' if playlist else '.ts', allow_local=allow_local,
                                 prefix=prefix, reached=reached, expires=expires)
        out, previous = [], ''
        for line in text.splitlines():
            if line.startswith('#'):
                line = URI_ATTRIBUTE.sub(lambda m: f'URI="{link(m.group(1), line)}"', line)
            elif line.strip():
                line = link(line, previous)
            out.append(line)
            if line.strip(): previous = line
        return ('\n'.join(out) + '\n').encode()

    def close(self):
        self.checks.shutdown(wait=False, cancel_futures=True)
        self.player.close()
        if self.remote: self.remote.close()
        if self.screens: self.screens.close()
        if self.tv_server: self.tv_server.shutdown(); self.tv_server.server_close()


def serve(config, host='0.0.0.0', port=PORT):
    try:
        server, web, links = start(config, host, port)
    except OSError as exc:
        print(f'Cannot listen on port {port}: {exc}. Try --web-port with another number.')
        return 2
    tv.warm()
    def warm_games():
        for league in ('nba', 'nfl'):
            try: web.games_for(league, app.default_day())
            except Exception: pass
    threading.Thread(target=warm_games, daemon=True).start()
    print('Sports CLI web is running. Open one of these on your phone:\n')
    for link in links: print(f'  {link}')
    print('\nThe link is the password; share it only with people you trust. Press Ctrl+C to stop.')
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        server.server_close(); web.close()
    return 0


LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex"><meta name="theme-color" content="#0a0a0a"><meta name="color-scheme" content="dark">
<title>Sign in · Sports CLI</title>
<style>*{box-sizing:border-box}html{color-scheme:dark;-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0a0a0a;color:#ededed;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;padding:24px 20px}
form{width:min(320px,100%);display:grid;gap:12px}
h1{margin:0;font:600 15px/1.3 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.err{margin:0;font-size:14px;color:#ef4444}
input,button{height:46px;border-radius:6px;font:inherit;font-size:16px}
input{width:100%;padding:0 12px;border:1px solid #2a2a2a;background:#111;color:#ededed}
input::placeholder{color:#6b6b6b}
button{border:0;background:#ededed;color:#0a0a0a;font-weight:600;cursor:pointer}
input:focus,button:focus{outline:2px solid #ededed;outline-offset:2px}
</style></head><body>
<form method="post" action="/login"><h1>sports-cli</h1>
__NOTE__
<input type="password" name="password" placeholder="Password" aria-label="Password" autocomplete="current-password" autofocus required maxlength="256" enterkeyhint="go">
<input type="hidden" name="csrf" value="__CSRF__"><button>Sign in</button></form></body></html>
"""

LOGOUT = """<form method="post" action="/logout" class="logout-form">
<input type="hidden" name="csrf" value="__CSRF__"><button class="tab">Sign out</button></form>"""


class _NoTimeout:
    def settimeout(self, _value):
        pass


class _WsgiHeaders:
    def __init__(self, environ):
        self._values = {}
        for key, value in environ.items():
            if key.startswith('HTTP_') and key not in ('HTTP_CONTENT_TYPE', 'HTTP_CONTENT_LENGTH'):
                self._add(key[5:].replace('_', '-'), value)
        if environ.get('CONTENT_TYPE'):
            self._add('Content-Type', environ['CONTENT_TYPE'])
        if environ.get('CONTENT_LENGTH'):
            self._add('Content-Length', environ['CONTENT_LENGTH'])

    def _add(self, name, value):
        self._values.setdefault(name.lower(), []).append(value)

    def get(self, name, default=None):
        found = self._values.get(name.lower())
        return found[0] if found else default

    def get_all(self, name):
        return list(self._values.get(name.lower(), []))

    def __contains__(self, name):
        return name.lower() in self._values


def start(config, host='0.0.0.0', port=PORT, *, behind_proxy=False, stateless=False, proxy_secret='',
          directory=None, bind=True, public_host=False, store=None):
    """The web page's server, bound but not yet serving, with its Web and its links. Raises OSError.

    bind=False returns a WSGI callable instead of a listening socket, for a function host; public_host serves
    the page at / with no login, and is the only page that may run there.
    """
    if public_host == bind or public_host != stateless or public_host != behind_proxy:
        raise OSError('the hosted page is public, keeps no state and runs behind its host; the page on this computer is none of these')
    if stateless and len(proxy_secret) < 16: raise OSError('SPORTS_WEB_SECRET is required')
    token = config.get('web_token')
    if not token:
        token = config['web_token'] = secrets.token_urlsafe(12)
        if not public_host: app.save_config(config)
    web = Web(config, token, stateless=stateless, proxy_secret=proxy_secret, store=store, public_host=public_host)
    auth = webauth.Auth(directory or app.CONFIG.parent)
    gated = auth.enabled and not public_host
    loopback_only = webauth.is_loopback(host)
    if gated and not loopback_only:
        web.close()
        raise OSError('a password is set, so the page must stay on this computer behind an HTTPS tunnel: use --web-host 127.0.0.1')

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *args): pass

        def setup(self):
            super().setup(); self.extra = []

        def secure_transport(self):
            """Password mode only talks to a local tunnel that says the browser used https."""
            return loopback_only and self.trusted_proxy() and self.headers.get('X-Forwarded-Proto') == 'https'

        def trusted_proxy(self):
            return webauth.is_loopback(self.client_address[0])

        def client_id(self):
            # Both tunnels put the address they saw last in X-Forwarded-For: Tailscale Funnel replaces the header,
            # Cloudflare appends to it. Anything earlier, and CF-Connecting-IP through Funnel, is the visitor's own claim.
            forwarded = ','.join(self.headers.get_all('X-Forwarded-For') or []).rpartition(',')[2].strip()
            if self.trusted_proxy() and forwarded:
                try: return str(ipaddress.ip_address(forwarded))
                except ValueError: pass
            return self.client_address[0]

        def cookies(self):
            jar = http.cookies.SimpleCookie()
            try: jar.load(self.headers.get('Cookie', ''))
            except http.cookies.CookieError: pass
            return {name: morsel.value for name, morsel in jar.items()}

        def cookie(self, name, value, max_age=None):
            text = f'{name}={value}; Path=/; Secure; HttpOnly; SameSite=Strict'
            return text + (f'; Max-Age={max_age}' if max_age is not None else '')

        def redirect(self, location):
            self.send_response(303); self.send_header('Location', location)
            for cookie in self.extra: self.send_header('Set-Cookie', cookie)
            self.send_header('Cache-Control', 'no-store'); self.send_header('Content-Length', '0')
            self.end_headers()

        def login_page(self, status=200, message='', wait=0):
            existing = self.cookies().get(webauth.CSRF_COOKIE, '')
            csrf = existing if len(existing) >= 16 and all(c.isalnum() or c in '-_' for c in existing) else secrets.token_urlsafe(24)
            if csrf != existing:
                self.extra.append(self.cookie(webauth.CSRF_COOKIE, csrf))
            note = f'<p class="err">{html.escape(message)}</p>' if message else ''
            body = LOGIN.replace('__NOTE__', note).replace('__CSRF__', csrf).encode()
            if wait: self.extra.append(f'Retry-After: {wait}')
            self.reply(status, body, 'text/html; charset=utf-8')

        def authenticate(self):
            """True when the request carries a live session; otherwise sends the login page or a redirect."""
            session = self.cookies().get(webauth.SESSION_COOKIE, '')
            valid, renewed = auth.check_session(session)
            if not valid: return False
            if renewed: self.extra.append(self.cookie(webauth.SESSION_COOKIE, session, webauth.SESSION_SECONDS))
            self.session = session
            return True

        def read_form(self):
            lengths = self.headers.get_all('Content-Length') or ['']
            text = lengths[0]
            length = int(text) if len(lengths) == 1 and text.isascii() and text.isdigit() and len(text) < 8 else -1
            if not 0 <= length <= 4096 or 'Transfer-Encoding' in self.headers:
                self.close_connection = True
                self.reply(413 if length > 4096 else 400, b'Bad request', 'text/plain'); return None
            self.connection.settimeout(10)
            try: body = self.rfile.read(length)
            except OSError: body = b''
            finally: self.connection.settimeout(None)
            if len(body) != length:
                self.close_connection = True
                self.reply(400, b'Bad request', 'text/plain'); return None
            return dict(urllib.parse.parse_qsl(body.decode('utf-8', 'replace'), keep_blank_values=True))

        def read_json_body(self, max_bytes):
            lengths = self.headers.get_all('Content-Length') or ['']
            text = lengths[0]
            length = int(text) if len(lengths) == 1 and text.isascii() and text.isdigit() and len(text) < 9 else -1
            framed = getattr(self, '_framed', False)
            if 'Transfer-Encoding' in self.headers and not framed:
                self.close_connection = True
                self.reply(400, b'Bad request', 'text/plain'); return None
            if length < 0 and framed:
                try: body = self.rfile.read(max_bytes + 1)
                except OSError: body = b''
                if len(body) > max_bytes:
                    self.reply(413, json.dumps({'error': 'payload too large'}).encode(), 'application/json'); return None
            elif length > max_bytes:
                self.close_connection = True
                self.reply(413, json.dumps({'error': 'payload too large'}).encode(), 'application/json'); return None
            elif length < 0:
                self.close_connection = True
                self.reply(400, json.dumps({'error': 'bad content length'}).encode(), 'application/json'); return None
            else:
                self.connection.settimeout(10)
                try: body = self.rfile.read(length)
                except OSError: body = b''
                finally: self.connection.settimeout(None)
                if len(body) != length:
                    self.close_connection = True
                    self.reply(400, json.dumps({'error': 'incomplete body'}).encode(), 'application/json'); return None
            try:
                return json.loads(body.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                self.reply(400, json.dumps({'error': 'invalid json'}).encode(), 'application/json'); return None

        def same_origin(self):
            origins = self.headers.get_all('Origin') or []
            return len(origins) == 1 and origins[0] == 'https://' + (self.headers.get('Host') or '!')

        def handle_one_request(self):
            try:
                self.raw_requestline = self.rfile.readline(65537)
                if len(self.raw_requestline) > 65536:
                    self.requestline = ''
                    self.request_version = ''
                    self.command = ''
                    self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                    return
                if not self.raw_requestline:
                    self.close_connection = True
                    return
                if not self.parse_request():
                    return
                self.dispatch()
                self.wfile.flush()
            except (TimeoutError, socket.timeout) as exc:
                self.log_error('Request timed out: %r', exc)
                self.close_connection = True

        def dispatch(self):
            self.extra = []
            # HEAD is a GET without the body: Apple TV's player can ask it before fetching a stream.
            self.head_only = self.command == 'HEAD'
            method = 'GET' if self.head_only else self.command
            try:
                parts = urllib.parse.urlsplit(self.path)
                path, bad_target = parts.path, False
            except ValueError:
                parts, path, bad_target = None, '', True
            if gated and not self.secure_transport():
                self.close_connection = True
                return self.reply(400, b'Open this page through its https link.', 'text/plain')
            if bad_target:
                self.close_connection = True
                if method == 'POST': return self.reply(404, b'Not found', 'text/plain')
                return self.reply(400, b'Bad request', 'text/plain')
            if not gated and not public_host and method == 'POST':
                self.close_connection = True
                return self.reply(404, b'Not found', 'text/plain')
            access = route_access(method, path, token, public_host=public_host)
            if public_host and method == 'POST' and not csrf_ok(self.headers):
                self.close_connection = True
                return self.reply(403, b'Forbidden', 'text/plain')
            if not gated and not public_host and path in ('/', '/login', '/logout'):
                access = None
            if gated and method == 'POST':
                if access is None or not self.same_origin():
                    self.close_connection = True
                    denied = access is not None
                    return self.reply(403 if denied else 404, b'Forbidden' if denied else b'Not found', 'text/plain')
            if gated and access == SESSION and not self.authenticate():
                if method == 'GET': return self.redirect('/login')
                self.close_connection = True
                return self.reply(403, b'Forbidden', 'text/plain')
            if access is None:
                if gated and method == 'GET' and not self.authenticate():
                    return self.redirect('/login')
                if method not in ('GET', 'POST'):
                    return self.send_error(501, "Unsupported method (%r)" % method)
                return self.reply(404, b'Not found', 'text/plain')
            self.serve(method, parts)

        def serve_login(self):
            form = self.read_form()
            if form is None: return
            expected = self.cookies().get(webauth.CSRF_COOKIE, '')
            if not expected or not webauth.same(form.get('csrf', ''), expected):
                return self.reply(403, b'Forbidden', 'text/plain')
            verdict, detail = auth.attempt(self.client_id(), form.get('password', ''))
            if verdict == 'locked':
                return self.login_page(429, 'Too many attempts. Try again later.', detail)
            if verdict == 'bad':
                return self.login_page(401, 'That password is not right.')
            self.extra.append(self.cookie(webauth.SESSION_COOKIE, detail, webauth.SESSION_SECONDS))
            self.extra.append(self.cookie(webauth.CSRF_COOKIE, '', 0))
            self.redirect(f'/{token}/')

        def serve_logout(self):
            form = self.read_form()
            if form is None: return
            if not webauth.same(form.get('csrf', ''), auth.csrf_for(self.session)):
                return self.reply(403, b'Forbidden', 'text/plain')
            auth.end_session(self.session)
            self.extra.append(self.cookie(webauth.SESSION_COOKIE, '', 0))
            self.redirect('/login')

        def serve_media(self, rel):
            """An episode file or its subtitle file, streamed with byte ranges so the player can seek."""
            target = shows.resolve(rel)
            if target is None: return self.reply(404, b'Not found', 'text/plain')
            kind = {'.vtt': 'text/vtt; charset=utf-8', '.srt': 'text/plain; charset=utf-8',
                    '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.webm': 'video/webm',
                    '.mkv': 'video/x-matroska'}.get(target.suffix.lower(), 'application/octet-stream')
            try: size = target.stat().st_size
            except OSError: return self.reply(404, b'Not found', 'text/plain')
            start, end, partial = 0, max(0, size - 1), False
            wanted = self.headers.get('Range', '')
            if wanted.startswith('bytes=') and size:
                first, _, last = wanted[6:].split(',')[0].strip().partition('-')
                try:
                    if first: start, end = int(first), (int(last) if last else size - 1)
                    elif last: start, end = max(0, size - int(last)), size - 1
                    start = max(0, min(start, size - 1)); end = max(start, min(end, size - 1)); partial = True
                except ValueError: start, end, partial = 0, size - 1, False
            self.send_response(206 if partial else 200)
            self.send_header('Content-Type', kind)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'private, max-age=86400' if target.suffix.lower() in ('.mp4', '.m4v', '.webm') else 'private, max-age=600')
            self.send_header('Content-Length', str(max(0, end - start + 1) if size else 0))
            if partial: self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            for cookie in self.extra: self.send_header('Set-Cookie', cookie)
            self.end_headers()
            if self.head_only: return
            remaining = end - start + 1 if size else 0
            with open(target, 'rb') as source:
                # The kernel copies the file straight to the socket, so a phone
                # pulling a 2 GB episode does not spend Python time in read/write loops.
                try:
                    if remaining and hasattr(self.connection, 'sendfile'):
                        self.connection.sendfile(source, start, remaining); return
                except (OSError, AttributeError):
                    pass
                source.seek(start)
                while remaining > 0:
                    chunk = source.read(min(1048576, remaining))
                    if not chunk: break
                    self.wfile.write(chunk); remaining -= len(chunk)

        def reply(self, status, body, kind, *, compress=False, keep=False, piece=False):
            encoding = None
            tag = f'W/"{hashlib.sha256(body).hexdigest()[:20]}"' if keep else ''
            if tag and self.headers.get('If-None-Match', '') == tag: status, body, compress = 304, b'', False
            if compress and len(body) >= 1024:
                for value in self.headers.get('Accept-Encoding', '').lower().split(','):
                    entries = [part.strip() for part in value.split(';')]
                    if entries and entries[0] == 'gzip':
                        quality = next((part[2:].strip() for part in entries[1:] if part.startswith('q=')), '')
                        try: accepts_gzip = not quality or float(quality) > 0
                        except ValueError: accepts_gzip = False
                        if accepts_gzip:
                            body = gzip.compress(body, compresslevel=3, mtime=0)
                            encoding = 'gzip'
                        break
            self.send_response(status); self.send_header('Content-Type', kind)
            if compress: self.send_header('Vary', 'Accept-Encoding')
            if encoding: self.send_header('Content-Encoding', encoding)
            if tag: self.send_header('ETag', tag)
            # Players ask for the same video piece more than once; the copy they have saves the second download.
            self.send_header('Cache-Control', 'private, no-cache' if keep else 'private, max-age=120' if piece else 'no-store'); self.send_header('Content-Length', str(len(body)))
            self.send_header('X-Content-Type-Options', 'nosniff'); self.send_header('Referrer-Policy', 'same-origin')
            if gated: self.send_header('X-Frame-Options', 'DENY')
            for header in self.extra:
                name, _, value = header.partition(': ') if header.startswith('Retry-After') else ('Set-Cookie', '', header)
                self.send_header(name, value)
            if self.close_connection: self.send_header('Connection', 'close')
            self.end_headers()
            if not getattr(self, 'head_only', False): self.wfile.write(body)

        def serve_telemetry_post(self):
            payload = self.read_json_body(hosted_telemetry.MAX_BODY_BYTES)
            if payload is None:
                return
            events, err = hosted_telemetry.parse_batch(payload)
            if err is not None:
                return self.reply(400, json.dumps({'error': err}).encode(), 'application/json')
            accepted = 0
            if events:
                try:
                    accepted = web.hosted_store().record_telemetry(events)
                except Exception:
                    accepted = 0
            return self.reply(202, json.dumps({'accepted': accepted}).encode(), 'application/json')

        def serve_telemetry_get(self, query):
            ok, status = hosted_telemetry.check_telemetry_token(self.headers)
            if not ok:
                msg = b'Not found' if status == 404 else b'Forbidden'
                return self.reply(status, msg, 'text/plain')
            try:
                hours = max(1, min(168, int(query.get('hours', '24'))))
            except (ValueError, TypeError):
                hours = 24
            try:
                limit = max(1, min(1000, int(query.get('limit', '200'))))
            except (ValueError, TypeError):
                limit = 200
            event = (query.get('event') or '').strip() or None
            if event is not None and event not in hosted_telemetry.ALLOWED_EVENTS:
                event = None
            session_id = (query.get('session_id') or '').strip() or None
            if session_id is not None and hosted_telemetry.SESSION_ID_RE.fullmatch(session_id) is None:
                session_id = None
            store = web.hosted_store()
            summary = store.telemetry_summary(hours=hours)
            events = store.query_telemetry(hours=hours, event=event, session_id=session_id, limit=limit)
            return self.reply(200, json.dumps({'summary': summary, 'events': events}).encode(), 'application/json')

        def serve_public(self, method, parts):
            """The hosted page: at /, and under its token for old bookmarks."""
            path = parts.path
            prefix = f'/{token}/' if path.startswith(f'/{token}/') else '/'
            if path == '/favicon.ico': return self.reply(204, b'', 'image/x-icon')
            if path == f'/{token}': return self.redirect('/')
            if path[len(prefix):] == 'api/telemetry':
                if method == 'POST': return self.serve_telemetry_post()
                return self.serve_telemetry_get(dict(urllib.parse.parse_qsl(parts.query)))
            self.serve_app(parts, prefix)

        def serve(self, method, parts):
            if public_host: return self.serve_public(method, parts)
            path, prefix = parts.path, f'/{token}/'
            if method == 'POST' and path == '/logout':
                return self.serve_logout()
            if method == 'POST' and path == '/login':
                return self.serve_login()
            if method == 'POST':
                return self.reply(404, b'Not found', 'text/plain')
            if path == '/favicon.ico':
                return self.reply(204, b'', 'image/x-icon')
            if path in ('/', '/login'):
                return self.redirect(prefix) if self.authenticate() else self.login_page()
            if path == f'/{token}':
                location = prefix + ('?' + parts.query if parts.query else '')
                self.send_response(308)
                self.send_header('Location', location)
                for cookie in self.extra: self.send_header('Set-Cookie', cookie)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.serve_app(parts, prefix)

        def serve_app(self, parts, prefix):
            path = parts.path[len(prefix):]
            query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
            try:
                if path in ('', 'index.html'):
                    browser, legacy = tv_browser(self.headers.get('User-Agent', ''))
                    page = PAGE.replace('<!--BROWSER-->', browser)
                    if legacy or query.get('tv') == '1':
                        head, _, rest = page.partition('<script>')
                        _, _, tail = rest.partition('</script>')
                        page = head + '<script src="tv-compat.js"></script>' + tail
                    logout = LOGOUT.replace('__CSRF__', auth.csrf_for(self.session)) if gated else ''
                    page = page.replace('<!--LOGOUT-->', logout)
                    if public_host: page = page.replace('data-hosted="0"', 'data-hosted="1"')
                    return self.reply(200, page.encode(), 'text/html; charset=utf-8', compress=True)
                if path == 'manifest.json': return self.reply(200, MANIFEST.encode(), 'application/manifest+json')
                if path == 'tv-compat.js':
                    with open(__file__.rsplit('/', 1)[0] + '/tv-compat.js', 'rb') as compat:
                        return self.reply(200, compat.read(), 'application/javascript; charset=utf-8', compress=True, keep=True)
                if path.startswith('media/'):
                    return self.serve_media(urllib.parse.unquote(path[len('media/'):]))
                if path.startswith('p/'):
                    body, kind = web.proxy(path[2:].split('.')[0])
                    return self.reply(200, body, kind, compress=kind.endswith('mpegurl'), piece=kind == 'video/mp2t')
                if path.startswith('tv/') and path[3:].partition('/')[2].startswith('media/'):
                    try: rel = web.tv_media(path[3:])
                    except LookupError: return self.reply(404, b'Not found', 'text/plain')
                    return self.serve_media(rel)
                if path.startswith('tv/'):
                    try: body, kind = web.tv_stream(path[3:])
                    except LookupError: return self.reply(404, b'Not found', 'text/plain')
                    return self.reply(200, body, kind, compress=kind.endswith('mpegurl'), piece=kind == 'video/mp2t')
                handler = (_HOSTED_HANDLERS if public_host else _API_HANDLERS).get(path)
                if handler is None: return self.reply(404, b'Not found', 'text/plain')
                self.reply(200, json.dumps(handler(web, query)).encode(), 'application/json',
                           compress=path in COMPRESSIBLE_ROUTES, keep=path in KEPT_ROUTES)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                try: self.reply(502, json.dumps({'error': str(exc) or type(exc).__name__}).encode(), 'application/json')
                except (BrokenPipeError, ConnectionResetError): pass

    class Request(Handler):
        def __init__(self, environ):
            self.client_address = (environ.get('REMOTE_ADDR') or '0.0.0.0', 0)
            self.headers = _WsgiHeaders(environ)
            if behind_proxy and environ.get('wsgi.url_scheme') == 'https' and not self.headers.get('X-Forwarded-Proto'):
                self.headers._add('X-Forwarded-Proto', 'https')
            self.command = environ.get('REQUEST_METHOD', 'GET')
            query = environ.get('QUERY_STRING', '')
            path = environ.get('PATH_INFO') or '/'
            self.path = path + (('?' + query) if query else '')
            self.rfile = environ['wsgi.input']
            self.wfile = self
            self.connection = _NoTimeout()
            self.close_connection = False
            self._framed = True
            self.extra = []
            self.request_version = 'HTTP/1.1'
            self._status, self._reason, self._sent, self._body = 500, 'Internal Server Error', [], []

        def write(self, data):
            self._body.append(data)

        def send_response(self, code, message=None):
            self._status = int(code)
            try:
                self._reason = message or HTTPStatus(self._status).phrase
            except ValueError:
                self._reason = message or 'Error'

        def send_header(self, name, value):
            self._sent.append((str(name), str(value)))

        def end_headers(self):
            pass

        def send_error(self, code, message=None):
            self.reply(int(code), (message or 'Error').encode(), 'text/plain')

        def log_message(self, *args):
            pass

    def wsgi(environ, start_response):
        request = Request(environ)
        try:
            request.dispatch()
        except Exception:
            if not request._sent:
                request.reply(500, b'Error', 'text/plain')
        hop = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailers', 'transfer-encoding', 'upgrade'}
        headers = [(name, value) for name, value in request._sent if name.lower() not in hop]
        start_response(f'{request._status} {request._reason}', headers)
        return [b''.join(request._body)]

    if not bind: return wsgi, web, []
    try: server = relay._Server((host, port), Handler)
    except OSError:
        web.close(); raise
    if gated and not webauth.is_loopback(server.server_address[0]):
        server.server_close(); web.close()
        raise OSError('a password is set, but the page would listen beyond this computer: use --web-host 127.0.0.1')
    server.daemon_threads = True
    port = server.server_address[1]
    lan = lan_address()
    if lan and not gated and host in ('0.0.0.0', '', '::', lan):
        web.tv_origin = f'http://{lan}:{port}'
    web.tv_links_on = gated
    if web.tv_links_on: web.restore_tv_links()
    if gated and lan and os.environ.get('SPORTS_WEB_TV_PORT', '') != '0':
        tv_port = int(os.environ.get('SPORTS_WEB_TV_PORT') or (port + TV_PORT_OFFSET if port else 0))

        class TvHandler(Handler):
            """The home-network port: a screen in the house fetches its TV link here instead of through
            the tunnel. It serves GET and HEAD of `stream` routes (random TV links) and nothing else, so no
            page, API, session or password form is reachable from the network."""
            def dispatch(self):
                self.extra = []
                self.head_only = self.command == 'HEAD'
                try: path = urllib.parse.urlsplit(self.path).path
                except ValueError: path = ''
                if self.command not in ('GET', 'HEAD') or route_access('GET', path, token) != STREAM:
                    self.close_connection = True
                    return self.reply(404, b'Not found', 'text/plain')
                self.serve_app(urllib.parse.urlsplit(self.path), f'/{token}/')

        try:
            tv_server = relay._Server((lan, tv_port), TvHandler)
            tv_server.daemon_threads = True
            threading.Thread(target=tv_server.serve_forever, name='tv-links', daemon=True).start()
            web.tv_lan_origin = f'http://{lan}:{tv_server.server_address[1]}'
            web.tv_server = tv_server
        except OSError:
            pass  # sandboxed or taken: screens on the network cannot be sent streams, the rest still works
    return server, web, [f'http://{address}:{port}/{token}/' for address in addresses()]


def hosted_wsgi():
    """The public web page as one WSGI callable. No login. Secret for tickets is generated and stored."""
    token = os.environ.get('SPORTS_WEB_TOKEN', '').strip()
    if TOKEN_TEXT.fullmatch(token or '') is None:
        token = 'live'
    secret = os.environ.get('SPORTS_WEB_SECRET', '').strip()
    if len(secret) < 16:
        secret = hosteddb.proxy_secret()
    directory = tempfile.mkdtemp(prefix='sports-web-')
    wsgi, web, _links = start(
        {'web_token': token}, host='0.0.0.0', behind_proxy=True, stateless=True,
        proxy_secret=secret, directory=directory, bind=False, public_host=True, store=hosteddb.Store())
    wsgi.web = web
    return wsgi


def addresses():
    """Tailscale names first (they work away from home), then this computer's Wi-Fi address."""
    found = []
    command = shutil.which('tailscale') or '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
    try:
        status = json.loads(subprocess.run([command, 'status', '--json'], capture_output=True, timeout=5).stdout)
        me = status.get('Self') or {}
        # The name and the 100.x address reach the same computer; list the address only when there is no name.
        if me.get('DNSName'): found.append(me['DNSName'].rstrip('.'))
        else: found.extend(ip for ip in me.get('TailscaleIPs') or [] if '.' in ip)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    lan = lan_address()
    if lan: found.append(lan)
    return list(dict.fromkeys(found)) or ['localhost']


def lan_address():
    """This computer's address on the network it reaches the internet through, or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('192.0.2.1', 9)); return probe.getsockname()[0]
    except OSError:
        return None


MANIFEST = json.dumps({'name': 'Sports CLI', 'short_name': 'Sports', 'display': 'standalone',
                       'background_color': '#0a0a0a', 'theme_color': '#0a0a0a', 'start_url': '.'})

def tv_browser(agent):
    """Show only the reported browser family and major version; do not log the header."""
    agent = agent[:512]
    tv = bool(re.search(r'web0s|webos|netcast|tizen|smart[- ]?tv|hbbtv|viera|bravia', agent, re.I))
    for pattern, name, min_major in [
        (r'(?:Chrome|Chromium)/([0-9]{1,3})\b', 'Chromium', 70),
        (r'Firefox/([0-9]{1,3})\b', 'Firefox', 63),
        (r'Version/([0-9]{1,3})\b[^\n]*Safari/', 'Safari', 13),
    ]:
        match = re.search(pattern, agent)
        if match:
            return name + ' ' + match.group(1), tv or int(match.group(1)) < min_major
    return ('Smart TV browser' if tv else 'Browser version not reported'), True


PAGE = r'''<!doctype html>
<html lang="en" data-hosted="0"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Sports">
<meta name="theme-color" content="#0a0a0a">
<meta name="color-scheme" content="dark">
<link rel="manifest" href="manifest.json">
<title>Sports CLI</title>
<style>
/* Plain color values, no CSS variables: older TV browsers ignore any rule that uses one. */
*,*::before,*::after{box-sizing:border-box}
html{background:#0a0a0a;color-scheme:dark;-webkit-tap-highlight-color:transparent;-webkit-text-size-adjust:100%}
body{margin:0;background:#0a0a0a;color:#ededed;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased;padding:env(safe-area-inset-top,0px) env(safe-area-inset-right,0px) env(safe-area-inset-bottom,0px) env(safe-area-inset-left,0px)}
a{color:inherit;text-decoration:none}
a,button{touch-action:manipulation;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
button,input{font:inherit;color:inherit}
button{cursor:pointer}
h1,h2,p{margin:0}
a:focus,button:focus,input:focus,video:focus{outline:2px solid #ededed;outline-offset:2px}
a:focus:not(:focus-visible),button:focus:not(:focus-visible){outline:none}
.mono,.brand,.chip,.date,.row,.s,.sec,.note,#status,.empty{font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,"Liberation Mono",monospace}
header{position:sticky;top:0;z-index:3;background:#0a0a0a;border-bottom:1px solid #222}
.hdr{max-width:720px;margin:0 auto;padding:0 16px;min-height:50px;display:flex;align-items:center;gap:8px}
.brand{flex:1;min-width:0;font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.nav{display:flex;gap:2px}
.tab{display:inline-flex;align-items:center;min-height:36px;padding:0 10px;border:0;border-radius:6px;background:transparent;color:#8f8f8f;font-size:14px;font-weight:500}
.tab.on{color:#ededed;background:#1a1a1a}
.logout-form{margin:0;display:flex}
main{display:block;max-width:720px;margin:0 auto;padding:14px 16px 56px}
.head{display:flex;align-items:center;gap:10px}
#title,#back{margin-bottom:12px}
#title{flex:1;min-width:0;font-size:17px;font-weight:600;line-height:1.3;overflow-wrap:anywhere}
.btn,.chip{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:36px;padding:0 12px;border:1px solid #2a2a2a;border-radius:6px;background:#111;color:#ededed;font-size:13px;font-weight:500;white-space:nowrap}
.btn:disabled{opacity:.5}
.btn.on{background:#ededed;border-color:#ededed;color:#0a0a0a}
#back{display:none;padding:0 11px}
.watch{width:100%;min-height:48px;font-size:16px;font-weight:600;background:#ededed;border-color:#ededed;color:#0a0a0a}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.chip{min-height:32px;padding:0 9px;font-size:12px;color:#8f8f8f}
.chip.on{background:#ededed;border-color:#ededed;color:#0a0a0a}
.bar{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin:0 0 10px}
.date{min-width:104px;text-align:center;font-size:13px;font-weight:500}
.push{margin-left:auto}
.list{border:1px solid #222;border-radius:8px;overflow:hidden;background:#111;counter-reset:n}
.row{position:relative;display:block;width:100%;padding:11px 12px 11px 42px;border:0;border-top:1px solid #1c1c1c;background:transparent;color:#ededed;text-align:left;counter-increment:n}
.row:first-child{border-top:0}
.row::before{content:counter(n);position:absolute;left:0;top:13px;width:30px;text-align:right;font-size:12px;color:#6b6b6b}
.row.active{background:#1c1c1c;box-shadow:inset 2px 0 0 #ededed}
.t{display:block;font:500 15px/1.35 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;overflow-wrap:anywhere}
.s{display:block;margin-top:3px;font-size:12px;line-height:1.4;color:#8f8f8f;overflow-wrap:anywhere}
.live{margin-right:7px;color:#ef4444;font-size:11px;font-weight:600;letter-spacing:.04em}
.ok{color:#22c55e}.lag{color:#eab308}.fail{color:#ef4444}.wait{color:#8f8f8f}
.sec{margin:18px 0 7px;font-size:11px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:#8f8f8f}
.sec span{margin-left:8px;letter-spacing:0;text-transform:none;font-weight:400;color:#6b6b6b}
.note{display:flex;align-items:center;justify-content:space-between;gap:8px;min-height:32px;margin:8px 0 6px;font-size:12px;color:#8f8f8f}
.link{border:0;background:transparent;padding:6px 0;color:#ededed;text-decoration:underline;text-underline-offset:3px;font-size:12px}
.foot{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.empty{padding:22px 14px;color:#8f8f8f;font-size:13px;line-height:1.5}
.empty strong{display:block;margin-bottom:3px;font-weight:500;color:#ededed}
.empty .btn{margin-top:12px}
.search{display:flex;gap:6px;margin:0 0 12px}
.search input{flex:1;min-width:0;height:44px;padding:0 12px;border:1px solid #2a2a2a;border-radius:6px;background:#111;font-size:16px;-webkit-appearance:none;appearance:none}
.search input::placeholder{color:#6b6b6b}
.search input::-webkit-search-cancel-button{-webkit-appearance:none;display:none}
.search .btn{display:none}
.search.has .btn{display:inline-flex}
#player-wrap{display:none;margin:0 0 12px}
video{display:block;width:100%;aspect-ratio:16/9;background:#000;border:1px solid #222;border-radius:8px;object-fit:contain}
#jump-live,#cast{display:none;margin:8px 6px 0 0}
#cast-panel{display:none;margin-top:8px;padding:10px 12px;border:1px solid #222;border-radius:8px;background:#111;font-size:14px}
#cast-panel button{display:block;width:100%;min-height:42px;margin:8px 0 0;padding:0 12px;border:1px solid #2a2a2a;border-radius:6px;background:#161616;text-align:left}
#cast-panel input{width:6em;margin:8px 0 0;padding:6px 8px;border:1px solid #2a2a2a;border-radius:6px;background:#0a0a0a;font-size:20px;letter-spacing:.2em}
#status{margin:0 0 10px;font-size:12px;line-height:1.5;color:#8f8f8f}
#status:empty{display:none}
.row,.tab,.chip,.btn,input,video{scroll-margin:70px}
@media (hover:hover) and (pointer:fine){
.tab:hover{color:#ededed}
.row:hover,.btn:hover,.chip:hover{background:#1a1a1a}
.btn.on:hover,.chip.on:hover,.watch:hover{background:#fff;color:#0a0a0a}
}
@media (max-width:430px){
.hdr{gap:4px;padding:0 12px}.tab{padding:0 8px}main{padding-left:12px;padding-right:12px}
}
@media (min-width:1200px) and (min-height:600px){
.hdr,main{max-width:960px}.t{font-size:17px}.s,.note,#status{font-size:14px}.tab{font-size:16px}
}
@media (prefers-reduced-motion:reduce){*{transition:none !important;animation:none !important;scroll-behavior:auto !important}}
</style></head><body>
<header><div class="hdr"><a class="brand" href="#/">sports-cli</a>
<nav class="nav" aria-label="Sections"><a class="tab" id="tab-sports" href="#/">Sports</a><a class="tab" id="tab-tv" href="#/tv">TV</a><a class="tab" id="tab-replays" href="#/replays">Replays</a><a class="tab" id="tab-search" href="#/search">Search</a></nav><!--LOGOUT--></div></header>
<main>
<div class="head"><button type="button" id="back" class="btn" data-act="back" aria-label="Back">&larr;</button><h1 id="title">Sports</h1></div>
<div id="player-wrap"><video id="video" controls playsinline autoplay tabindex="0" x-webkit-airplay="allow"></video><button type="button" class="btn" id="jump-live" data-act="live">Jump to live</button><button type="button" class="btn" id="cast" data-act="cast">Play on TV</button><div id="cast-panel"></div></div>
<div id="status" role="status" aria-live="polite">Starting Sports CLI. If this stays here, try <a style="text-decoration:underline" href="?tv=1">TV compatibility mode</a>. Browser: <!--BROWSER-->.</div>
<div id="view"></div>
</main>
<script>
const HOSTED = !!document.documentElement && document.documentElement.getAttribute('data-hosted') === '1';
const view = document.getElementById('view'), statusLine = document.getElementById('status'), video = document.getElementById('video'), playerWrap = document.getElementById('player-wrap'), jumpLiveBtn = document.getElementById('jump-live'), castBtn = document.getElementById('cast'), castPanel = document.getElementById('cast-panel');
let hls = null, timer = null, channels = null, channelMap = null, leagues = null, replayLeagues = null, showFailed = false, sideFilter = 'all', route = 0, tvQuery = '';
function readPreference(key) {
  try { return window.localStorage.getItem(key); } catch (e) { return null; }
}
function writePreference(key, value) {
  try { window.localStorage.setItem(key, value); } catch (e) {}
}
let backupEnabled = readPreference('backup') !== '0';
let playback = null, activeSourceIdx = null, viewActions = {}, lastHash = null;
const searchCache = new Map(), titles = new Map(), scrollPos = new Map();
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const dec = s => { try { return decodeURIComponent(s || ''); } catch (e) { return s || ''; } };
const fmt = n => Number(n).toLocaleString();
const when = iso => new Date(iso).toLocaleString([], {weekday: 'short', hour: 'numeric', minute: '2-digit'});
const matchChannels = raw => {
  const ws = raw.toLowerCase().split(/\s+/).filter(w => w.length >= 2);
  const words = ws.length ? ws : [raw.toLowerCase()];
  return channels.filter(c => words.every(w => c.lc.includes(w)));
};
const RETRY = '<button type="button" class="btn" data-act="retry">Try again</button>';
const CLEAR = '<button type="button" class="btn" data-act="clear-q">Clear search</button>';
async function api(path) {
  const timeout = window.AbortSignal && typeof window.AbortSignal.timeout === 'function';
  const r = typeof window.fetch === 'function'
    ? await window.fetch(path, timeout ? {signal: window.AbortSignal.timeout(50000)} : undefined)
    : await legacyGet(path);
  if (r.redirected && /\/login(?:[?#]|$)/.test(r.url)) {
    throw new Error('Your session expired. Reload the page and sign in again.');
  }
  const data = await r.json().catch(() => {
    throw new Error(r.ok ? 'The server returned an unreadable response.' : `The server returned HTTP ${r.status}.`);
  });
  if (!r.ok) throw new Error(data.error || r.status); return data;
}
// Use only our existing relative, authenticated API routes.
function legacyGet(path) {
  return new Promise((resolve, reject) => {
    if (!/^api\//.test(path)) { reject(new Error('Invalid API path.')); return; }
    const request = new XMLHttpRequest();
    request.open('GET', path, true);
    request.timeout = 50000;
    request.onload = () => resolve({
      ok: request.status >= 200 && request.status < 300,
      status: request.status,
      redirected: !!request.responseURL,
      url: request.responseURL,
      json: () => Promise.resolve().then(() => JSON.parse(request.responseText)),
    });
    request.onerror = request.ontimeout = () => reject(new Error('Could not reach Sports CLI.'));
    request.send();
  });
}
let hlsLibrary;
function nativeHls() { return video.canPlayType('application/vnd.apple.mpegurl') || video.canPlayType('application/x-mpegurl'); }
function smartTv() { return /Tizen|SMART-TV|SmartTV|Web0S|webOS|NetCast|HbbTV|VIDAA|BRAVIA/i.test(navigator.userAgent); }
function browserHls() {
  const safari = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Safari\//.test(navigator.userAgent) && !/Chrome|Chromium|Android/.test(navigator.userAgent));
  // Chrome also plays HLS by itself now, but its player stops at a source switch; hls.js recovers. It is the fallback.
  if (safari) return Promise.resolve(null);
  if (!hlsLibrary) hlsLibrary = new Promise(resolve => {
    const script = document.createElement('script');
    script.src = 'https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js';
    script.onload = () => resolve(window.Hls);
    script.onerror = () => { script.parentNode.removeChild(script); hlsLibrary = null; resolve(null); };
    document.head.appendChild(script);
  });
  return hlsLibrary;
}
// Old TV browsers ignore classList.toggle's second argument.
function mark(el, name, on) { if (on) el.classList.add(name); else el.classList.remove(name); }
function frame(title, back, tab) {
  document.getElementById('title').textContent = title;
  document.getElementById('title').style.display = back ? 'block' : 'none';
  document.getElementById('back').style.display = back ? 'inline-flex' : 'none';
  for (const name of ['sports', 'tv', 'replays', 'search']) {
    const el = document.getElementById('tab-' + name);
    mark(el, 'on', tab === name);
    el.setAttribute('aria-current', tab === name ? 'page' : 'false');
  }
}
function cancelRetry(session) {
  if (!session) return;
  clearTimeout(session.retryTimer);
  clearTimeout(session.stallTimer);
  session.retryTimer = null;
  session.stallTimer = null;
  session.probing = false;
}
// Play on a TV in the house (Apple TV or another AirPlay screen): this computer tells the screen to fetch
// the stream from it over the home network, so the phone and the internet are left out.
function castClose() { castPanel.style.display = 'none'; castPanel.innerHTML = ''; }
function castShow(body) { castPanel.innerHTML = body + '<button type="button" data-act="cast-close">Close</button>'; castPanel.style.display = 'block'; }
async function castAction(act, el) {
  const session = playback;
  try {
    if (act === 'cast-close') { castClose(); return; }
    if (!session || !session.url) { say('Play something first, then send it to a TV.'); return; }
    if (act === 'cast' && HOSTED) { video.webkitShowPlaybackTargetPicker(); return; }
    if (act === 'cast') {
      castShow('<p>Looking for TVs on the home network…</p>');
      const list = (await api('api/screens')).screens || [];
      if (!list.length) { castShow('<p>No TV that takes AirPlay was found on the home network.</p>'); return; }
      castShow(list.map(s => '<button type="button" data-act="cast-to" data-id="' + esc(s.id) + '" data-name="' + esc(s.name)
        + '" data-ready="' + (s.paired || !s.needs_pairing ? '1' : '0') + '">' + esc(s.name)
        + (s.state === 'playing' ? ' · playing' : '') + (s.paired || !s.needs_pairing ? '' : ' · pair first') + '</button>'
        + (s.state === 'playing' || s.state === 'starting' ? '<button type="button" data-act="cast-stop" data-id="' + esc(s.id) + '">Stop ' + esc(s.name) + '</button>' : '')).join(''));
      return;
    }
    const id = el.getAttribute('data-id'), name = el.getAttribute('data-name') || 'the TV';
    if (act === 'cast-stop') { await api('api/screen/stop?screen=' + encodeURIComponent(id)); castClose(); say('Stopped ' + name + '.'); return; }
    if (act === 'cast-to' && el.getAttribute('data-ready') !== '1') {
      await api('api/screen/pair?screen=' + encodeURIComponent(id));
      castShow('<p>Type the four-digit code shown on ' + esc(name) + ':</p><input id="cast-code" inputmode="numeric" autocomplete="one-time-code" maxlength="4">'
        + '<button type="button" data-act="cast-code" data-id="' + esc(id) + '" data-name="' + esc(name) + '">Pair and play</button>');
      return;
    }
    if (act === 'cast-code') {
      const code = (document.getElementById('cast-code') || {}).value || '';
      await api('api/screen/pair?screen=' + encodeURIComponent(id) + '&code=' + encodeURIComponent(code));
    }
    const at = !session.isLive && video.currentTime > 0 ? video.currentTime : 0;
    castShow('<p>Starting on ' + esc(name) + '…</p>');
    await api('api/screen/play?screen=' + encodeURIComponent(id) + '&url=' + encodeURIComponent(session.url)
      + '&subtitles=' + encodeURIComponent(session.subtitles || '') + '&title=' + encodeURIComponent(session.title || '') + '&at=' + at);
    session.userPaused = true; cancelRetry(session); video.pause();
    castShow('<p>Playing on ' + esc(name) + '.</p><button type="button" data-act="cast-stop" data-id="' + esc(id) + '" data-name="' + esc(name) + '">Stop on ' + esc(name) + '</button>');
  } catch (e) { castShow('<p>' + esc(e.message || String(e)) + '</p>'); }
}
function stop() {
  castClose(); castBtn.style.display = 'none';
  summarize(playback);
  cancelRetry(playback);
  playback = null;
  activeSourceIdx = null;
  clearHls();
  video.pause(); video.removeAttribute('src'); video.load(); playerWrap.style.display = 'none';
}
function clearHls() {
  const previous = hls;
  hls = null;
  if (previous) previous.destroy();
}
function say(text) { statusLine.textContent = text || ''; }
function sayPlaying() { say('Playing' + (playback.note ? '. ' + playback.note : '.')); }
function requestPlayback(session) {
  const started = video.play();
  if (started && started.catch) started.catch(error => {
    if (playback === session && error.name === 'NotAllowedError') {
      session.userPaused = true;
      cancelRetry(session);
      say('Tap play to continue.');
    }
  });
}
function wireless() {
  return !!video.webkitCurrentPlaybackTargetIsWireless || !!video.remote && video.remote.state === 'connected';
}
function streamUrl(session) {
  // A TV playing over AirPlay fetches the stream itself. A link on this same site (password mode) works
  // for the phone too, so use it from the start and nothing changes when AirPlay begins; a home-network
  // address only reaches the TV, so switch to it then.
  if (session.tvUrl && session.tvUrl.charAt(0) === '/') return session.tvUrl;
  return wireless() && session.tvUrl ? session.tvUrl : session.url;
}
function watchPlayback(session) {
  if (playback !== session || !session || !session.url || session.userPaused || session.retryTimer ||
      session.resolving || document.hidden || video.ended) return;
  clearTimeout(session.stallTimer);
  // The TV plays the stream, not this page: reloading here would end AirPlay. An episode file keeps
  // downloading by itself when the connection is slow; reloading it only throws away what arrived.
  if (wireless() || session.progressive) { session.stallTimer = null; return; }
  session.stallTimer = setTimeout(() => {
    session.stallTimer = null;
    // A merged stream keeps its place while the server changes source, which can take 12 s. Opening a new
    // one starts at the live edge, a jump of its own, so the same address is tried once first.
    if (!document.hidden) retryPlayback(session, true, !session.merged || session.retries > 0);
  }, session.merged ? 25000 : 12000);
}
function jumpLive() {
  seekAsked = Date.now();
  if (hls && hls.liveSyncPosition) { video.currentTime = hls.liveSyncPosition; }
  else if (video.seekable && video.seekable.length) { video.currentTime = video.seekable.end(video.seekable.length - 1); }
}
function todayStr() {
  const now = new Date();
  if (typeof Intl === 'undefined' || !Intl.DateTimeFormat) {
    return now.getFullYear() + '-' + ('0' + (now.getMonth() + 1)).slice(-2) + '-' + ('0' + now.getDate()).slice(-2);
  }
  const date = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const [month, day, year] = date.format(now).split('/');
  return `${year}-${month}-${day}`;
}
function shiftDay(dayStr, delta) {
  const [y, m, d] = dayStr.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + delta));
  return dt.toISOString().slice(0, 10);
}
function formatDay(dayStr) {
  if (dayStr === todayStr()) return 'Today';
  const [y, m, d] = dayStr.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString([], {weekday: 'short', month: 'short', day: 'numeric'});
}
// Watch now: the server picks the source. A connection that cannot keep up gets a lighter one, remembered a few hours.
function savedCap() {
  const [cap, at] = String(readPreference('cap') || '').split('@').map(Number);
  return cap > 0 && Date.now() - at < 6 * 3600e3 ? cap : 0;
}
function playPath(session) { return session.path + (session.cap ? '&cap=' + session.cap : ''); }
function chose(session, data) {
  if (!session.auto || data.i === undefined) return;
  session.source = data.i; session.height = data.height || 0; session.revision = data.revision; session.slow = 0;
  activeSourceIdx = data.i;
  if (viewActions.redraw) viewActions.redraw();
}
function lighten(session, why) {
  if (playback !== session || !session.auto || !session.isLive || session.resolving || session.retryTimer || wireless()) return;
  const cap = !session.height || session.height > 720 ? 720 : 480;
  if (session.cap && session.cap <= cap) return;  // already asked for this or less
  session.cap = cap; session.slow = 0;
  writePreference('cap', cap + '@' + Date.now());
  report('lighter', {cap: cap, from: session.height, why: why});
  say('Your connection is slow. Switching to a lighter stream...');
  retryPlayback(session, true, true);
}
function retryPlayback(session, restart, renew = false) {
  if (playback !== session || session.userPaused || session.resolving || video.ended) return;
  clearTimeout(session.stallTimer);
  session.stallTimer = null;
  if (session.probing) {
    cancelRetry(session);
    restart = true;
  }
  if (session.retryTimer) return;
  if (session.retries >= 5) { say('The stream stopped. Try another source.'); return; }
  const delay = 500 * (2 ** session.retries++);
  session.healthySince = null;
  say('Stream interrupted. Reconnecting...');
  session.reconnects = (session.reconnects || 0) + 1;
  report('reconnect', Object.assign({why: renew ? 'stalled' : 'error', attempt: session.retries}, streamFacts()));
  session.retryTimer = setTimeout(async () => {
    session.retryTimer = null;
    if (playback !== session || session.userPaused) return;
    if (hls && !restart) {
      const position = video.currentTime;
      session.probing = true;
      session.retryTimer = setTimeout(() => {
        session.retryTimer = null;
        session.probing = false;
        if (video.currentTime < position + 0.25) retryPlayback(session, true, true);
        else watchPlayback(session);
      }, 5000);
      hls.startLoad();
      return;
    }
    if ((session.isLive || session.tvUrl) && (renew || session.retries > 1)) {
      session.resolving = true;
      const alternate = session.retries % 2 === 0 ? (session.auto ? '&skip=' + session.source : '&recover=1') : '';
      let data;
      try {
        data = await api(playPath(session) + alternate);
      } catch (e) {
      } finally {
        session.resolving = false;
      }
      if (playback !== session || session.userPaused) return;
      if (!data) { retryPlayback(session, true, true); return; }
      chose(session, data);
      session.url = data.url;
      session.tvUrl = data.tv_url;
      session.note = data.note; session.merged = !!data.merged;
    }
    if (!session.isLive && session.started && video.currentTime > 0) session.resumeAt = video.currentTime;
    session.restarting = true;
    try {
      if (hls) { clearHls(); startHls(session); }
      else if (video.getAttribute('src') === streamUrl(session)) video.load();
      else video.src = streamUrl(session);
    } finally {
      session.restarting = false;
    }
    requestPlayback(session);
    watchPlayback(session);
  }, delay);
}
function startHls(session) {
  const Hls = session.Hls;
  const player = hls = new Hls({liveSyncDurationCount: 3, capLevelToPlayerSize: true, maxBufferLength: 20, maxMaxBufferLength: 40, backBufferLength: 60});
  player.on(Hls.Events.ERROR, (_, error) => {
    if (hls === player && error.fatal) report('hls_error', {type: error.type, details: error.details, status: error.response ? error.response.code : 0});
    if (hls !== player || !error.fatal) return;
    const restart = error.type !== Hls.ErrorTypes.NETWORK_ERROR ||
      error.details === Hls.ErrorDetails.MANIFEST_LOAD_ERROR || error.details === Hls.ErrorDetails.MANIFEST_LOAD_TIMEOUT;
    retryPlayback(session, restart);
  });
  if (session.auto && Hls.Events.FRAG_LOADED) player.on(Hls.Events.FRAG_LOADED, (_, data) => {
    const load = data.frag && data.frag.stats && data.frag.stats.loading;
    if (hls !== player || !load || !data.frag.duration) return;
    // Video that takes about as long to arrive as to play will stall soon: change before it does.
    session.slow = load.end - load.start > data.frag.duration * 900 ? session.slow + 1 : 0;
    if (session.slow >= 2) lighten(session, 'slow');
  });
  player.loadSource(session.url);
  player.attachMedia(video);
}
const section = (title, note, body) => body ? `<h2 class="sec">${esc(title)}<span>${esc(note || '')}</span></h2>${body}` : '';
const empty = (title, sub = '', action = '') => `<div class="empty"><strong>${esc(title)}</strong>${esc(sub)}${action ? '<br>' + action : ''}</div>`;
const boxed = html => `<div class="list">${html}</div>`;
const loadingBox = text => boxed(`<div class="empty">${esc(text)}</div>`);
const SHORT = {ncaam: 'NCAAM', ncaaw: 'NCAAW', ncaaf: 'NCAAF', epl: 'EPL', ucl: 'UCL'};
const shortName = l => SHORT[l.id] || l.name.replace(/^Soccer:\s*/, '');
const chipsHtml = (items, active, href) => items.map(l => `<a class="chip${l.id === active ? ' on' : ''}" href="${href(l)}">${esc(shortName(l))}</a>`).join('');
const channelRow = c => {
  const shows = c.group === 'shows', n = c.count == null ? 1 : c.count;
  const meta = shows ? (n === 1 ? 'Episode' : n + ' episodes') : n + ' source' + (n === 1 ? '' : 's');
  return `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><span class="t">${esc(c.name)}</span><span class="s">${meta}</span></a>`;
};
const gameRow = (g, href) => `<a class="row" href="${href}"><span class="t">${g.state === 'live' ? '<span class="live">LIVE</span>' : ''}${esc(g.title)}</span><span class="s">${esc(when(g.start))}${g.tv ? ' · ' + esc(g.tv) : ''}</span></a>`;
const replayRow = r => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><span class="t">${esc(r.title)}</span><span class="s">${esc(r.day)} · ${r.count} source${r.count === 1 ? '' : 's'}</span></a>`;
const isList = hash => !['game', 'channel', 'replay'].includes(hash.replace(/^#\/?/, '').split('/')[0]);
function settle(hash) {
  const y = scrollPos.get(hash);
  if (y == null) return;
  scrollPos.delete(hash);
  scrollTo(0, y);
}
const setHash = hash => { try { history.replaceState(null, '', hash); lastHash = location.hash; } catch (e) {} };
async function sports(league, day) {
  const today = todayStr();
  league = league || readPreference('league') || 'nba';
  day = /^\d{4}-\d{2}-\d{2}$/.test(day || '') ? day : today;
  writePreference('league', league);
  frame('Sports', false, 'sports'); stop();
  viewActions = {};
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="chips">${leagues ? chipsHtml(leagues, league, l => `#/league/${l.id}/${day}`) : ''}</div>`
    + `<div class="bar"><a class="btn" href="#/league/${league}/${shiftDay(day, -1)}" aria-label="Previous day">&lsaquo;</a><span class="date">${esc(formatDay(day))}</span><a class="btn" href="#/league/${league}/${shiftDay(day, 1)}" aria-label="Next day">&rsaquo;</a>${day !== today ? `<a class="btn push" href="#/league/${league}">Today</a>` : ''}</div>`
    + `<div id="games">${loadingBox('Loading games…')}</div>`;
  const chips = view.querySelector('.chips'), list = document.getElementById('games');
  if (!leagues) api('api/leagues').then(data => {
    if (mine !== route) return;
    leagues = data;
    chips.innerHTML = chipsHtml(leagues, league, l => `#/league/${l.id}/${day}`);
  }).catch(() => { if (mine === route) chips.innerHTML = '<span class="s">Could not load leagues.</span>'; });
  try {
    const games = await api('api/games?league=' + encodeURIComponent(league) + '&day=' + encodeURIComponent(day));
    if (mine !== route) return;
    for (const g of games) titles.set(league + '/' + g.id, g.title);
    list.innerHTML = games.length
      ? `<div class="list">${games.map(g => gameRow(g, `#/game/${league}/${g.id}/${day}`)).join('')}</div>`
      : boxed(empty(day === today ? 'No live or upcoming games today' : 'No games on ' + formatDay(day), 'Try another day or league.'));
  } catch (e) {
    if (mine === route) list.innerHTML = boxed(empty("Couldn't load games", e.message, RETRY));
  }
  if (mine === route) settle(h);
}
async function tvList() {
  frame('Live TV', false, 'tv'); stop();
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="search"><input id="q" type="search" placeholder="Search channels and shows" aria-label="Search channels and shows" autocomplete="off" autocapitalize="none" spellcheck="false" enterkeyhint="search"><button type="button" class="btn" data-act="clear-q">Clear</button></div><div id="ch"></div>`;
  const q = document.getElementById('q'), box = document.getElementById('ch');
  q.value = tvQuery; mark(q.parentNode, 'has', !!tvQuery);
  let showLimit = 30, liveLimit = 60;
  const draw = () => {
    if (mine !== route || !channels) return;
    const raw = q.value.trim(), words = raw.toLowerCase().split(/\s+/).filter(Boolean);
    const hits = words.length ? matchChannels(raw) : channels;
    const series = hits.filter(c => c.group === 'shows');
    const pool = hits.filter(c => c.group !== 'shows');
    const live = words.length ? pool : pool.filter(c => c.featured).concat(pool.filter(c => !c.featured));
    const ss = series.slice(0, showLimit), ls = live.slice(0, liveLimit);
    let html = '';
    if (series.length) {
      html += section('TV Shows', `${fmt(series.length)} episode${series.length === 1 ? '' : 's'} · on this computer`, `<div class="list">${ss.map(channelRow).join('')}</div>`);
      if (series.length > ss.length) html += showLimit < 300 ? `<button type="button" class="btn" style="margin-top:10px" data-act="tv-more" data-k="s">Show more episodes (${fmt(series.length - ss.length)})</button>` : '<p class="note">Too many episodes to list — search to narrow.</p>';
    }
    if (live.length) {
      html += section('Live TV', `${fmt(live.length)} channel${live.length === 1 ? '' : 's'}`, `<div class="list">${ls.map(channelRow).join('')}</div>`);
      if (live.length > ls.length) html += liveLimit < 300 ? `<button type="button" class="btn" style="margin-top:10px" data-act="tv-more" data-k="l">Show more channels (${fmt(live.length - ls.length)})</button>` : '<p class="note">Too many channels to list — search to narrow.</p>';
    }
    if (!series.length && !live.length) {
      html = raw ? empty(`No channels match “${raw}”`, 'Check the spelling, or try a broader name.', CLEAR) : empty('No channels available', 'The channel directory is empty right now.');
    } else if (!words.length && channels.length > ss.length + ls.length) {
      html += `<p class="note">Type to search all ${fmt(channels.length)} channels and shows.</p>`;
    }
    box.innerHTML = html;
  };
  const reset = () => { showLimit = 30; liveLimit = 60; };
  q.oninput = () => { reset(); tvQuery = q.value; mark(q.parentNode, 'has', !!q.value); draw(); };
  viewActions = {
    'clear-q': () => { q.value = ''; tvQuery = ''; reset(); mark(q.parentNode, 'has', false); q.focus(); draw(); },
    'tv-more': el => { if (el.getAttribute('data-k') === 's') showLimit = Math.min(showLimit + 30, 300); else liveLimit = Math.min(liveLimit + 60, 300); draw(); },
  };
  if (channels) { draw(); settle(h); return; }
  box.innerHTML = loadingBox('Loading channels…');
  try {
    const data = await api('api/channels');
    if (mine !== route) return;
    channels = data.map(c => Object.assign({}, c, {lc: c.name.toLowerCase()}));
    channelMap = new Map(channels.map(c => [c.name, c]));
  } catch (e) {
    if (mine === route) { box.innerHTML = boxed(empty("Couldn't load channels", e.message, RETRY)); settle(h); }
    return;
  }
  draw(); settle(h);
}
async function replaysView(league) {
  frame('Replays', false, 'replays'); stop();
  viewActions = {};
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="chips">${replayLeagues ? chipsHtml(replayLeagues, league || (replayLeagues[0] && replayLeagues[0].id), l => `#/replays/${l.id}`) : ''}</div><div id="rep">${loadingBox('Loading replays…')}</div>`;
  const chips = view.querySelector('.chips'), box = document.getElementById('rep');
  try {
    if (!replayLeagues) replayLeagues = await api('api/replay_leagues');
  } catch (e) {
    if (mine === route) { box.innerHTML = boxed(empty("Couldn't load replay leagues", e.message, RETRY)); settle(h); }
    return;
  }
  if (mine !== route) return;
  league = league || (replayLeagues[0] && replayLeagues[0].id) || 'nba';
  chips.innerHTML = chipsHtml(replayLeagues, league, l => `#/replays/${l.id}`);
  try {
    const items = await api('api/replays?league=' + encodeURIComponent(league));
    if (mine !== route) return;
    const shown = items.slice(0, 80);
    box.innerHTML = items.length
      ? `<div class="list">${shown.map(replayRow).join('')}</div>` + (items.length > shown.length ? `<p class="note">Showing the first 80 of ${fmt(items.length)} replays — use Search to narrow.</p>` : '')
      : boxed(empty('No replays found', 'Try another league.'));
  } catch (e) {
    if (mine === route) box.innerHTML = boxed(empty("Couldn't load replays", e.message, RETRY));
  }
  if (mine === route) settle(h);
}
async function searchView(initial) {
  frame('Search', false, 'search'); stop();
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="search"><input id="sq" type="search" placeholder="Teams, games, channels, replays" aria-label="Search teams, games, channels, and replays" autocomplete="off" autocapitalize="none" spellcheck="false" enterkeyhint="search" value="${esc(initial || '')}"><button type="button" class="btn" data-act="clear-q">Clear</button></div><div id="sr"></div>`;
  const sq = document.getElementById('sq'), box = document.getElementById('sr');
  let seq = 0, debounce = null;
  const idle = () => empty('Find anything', 'Search teams, games, channels, or replays.');
  const known = c => (channelMap && channelMap.get(c.name)) || c;
  const localFor = query => channels ? matchChannels(query).slice(0, 40) : null;
  const results = (res, query) => {
    let html = '';
    const chans = res.channels || [], games = res.games || [], reps = res.replays || [];
    if (chans.length) html += section('Channels', `${chans.length} match${chans.length === 1 ? '' : 'es'}`, `<div class="list">${chans.map(c => channelRow(known(c))).join('')}</div>`);
    if (games.length) html += section('Live & Upcoming', `${games.length} game${games.length === 1 ? '' : 's'}`, `<div class="list">${games.map(g => { titles.set(g.league + '/' + g.id, g.title); return gameRow(g, `#/game/${g.league}/${g.id}`); }).join('')}</div>`);
    if (reps.length) html += section('Replays', `${reps.length} replay${reps.length === 1 ? '' : 's'}`, `<div class="list">${reps.map(replayRow).join('')}</div>`);
    return html || empty(`No matches for “${query}”`, 'Try a team, channel, or league name.', CLEAR);
  };
  const pending = local => (local && local.length
    ? section('Channels', `${local.length} match${local.length === 1 ? '' : 'es'}`, `<div class="list">${local.map(channelRow).join('')}</div>`) 
    : loadingBox('Searching…'));
  const run = async query => {
    const my = ++seq;
    try {
      const res = await api('api/search?q=' + encodeURIComponent(query));
      if (mine !== route || my !== seq) return;
      searchCache.set(query, res);
      box.innerHTML = results(res, query);
      settle(h);
    } catch (e) {
      if (mine !== route || my !== seq) return;
      box.innerHTML = empty("Couldn't search", e.message, '<button type="button" class="btn" data-act="retry-search">Try again</button>');
      settle(h);
    }
  };
  const lookup = query => {
    clearTimeout(debounce);
    const cached = searchCache.get(query);
    if (cached) { seq++; box.innerHTML = results(cached, query); settle(h); return; }
    const local = localFor(query);
    box.innerHTML = pending(local && local.length ? local : null);
    run(query);
  };
  const onQuery = () => {
    const query = sq.value.trim();
    mark(sq.parentNode, 'has', !!sq.value);
    clearTimeout(debounce);
    setHash(query ? '#/search/' + encodeURIComponent(query) : '#/search');
    if (!query) { seq++; box.innerHTML = idle(); settle(h); return; }
    const cached = searchCache.get(query);
    if (cached) { seq++; box.innerHTML = results(cached, query); settle(h); return; }
    const local = localFor(query);
    seq++;
    box.innerHTML = pending(local && local.length ? local : null);
    debounce = setTimeout(() => run(query), 170);
  };
  sq.oninput = onQuery;
  sq.onkeydown = ev => {
    if (ev.key !== 'Enter') return;
    ev.preventDefault();
    const query = sq.value.trim();
    if (query) lookup(query);
  };
  viewActions = {
    'clear-q': () => { sq.value = ''; mark(sq.parentNode, 'has', false); sq.focus(); onQuery(); },
    'retry-search': () => { const query = sq.value.trim(); if (query) lookup(query); },
  };
  sq.focus();
  if (initial) { mark(sq.parentNode, 'has', true); lookup(initial); }
  else { box.innerHTML = idle(); settle(h); }
}
async function sources(query, title, tab, isLive = true) {
  frame(title, true, tab); stop();
  sideFilter = 'all'; showFailed = false;
  const mine = route, rows = new Map();  // rows by source number, updated in place
  let revision, version = 0, loading = true, checksLeft = 0, problem = '', markup = '', request = 0, pressing = false;
  let order = [], best = [], shown = {}, wantAll = false;
  const cls = r => r.failed ? 'fail' : r.status.indexOf('May lag') === 0 ? 'lag' : r.ok ? 'ok' : 'wait';
  const line = (r, selected) => `<button type="button" class="row${selected === r.i ? ' active' : ''}" data-act="play" data-q="${esc(query)}" data-i="${r.i}" data-live="${isLive ? 1 : 0}" data-rev="${esc(revision)}" data-key="${esc(r.key)}"><span class="t">${esc(r.name)}</span><span class="s">${r.checking ? '' : `<span class="${cls(r)}">${esc(r.status)}</span>`}${[r.quality, r.side, r.failed ? '' : r.detail].filter(x => x && x !== '-').map(x => (r.checking ? '' : ' · ') + esc(x)).join(r.checking ? ' · ' : '')}</span></button>`;
  // A source joins the list when it passes its check, below the ones already there, and then keeps its place.
  const settle = data => {
    if (data.revision !== revision) { rows.clear(); order = []; shown = {}; }
    revision = data.revision; version = data.version || 0;
    data.sources.forEach(r => rows.set(r.i, r));
    best = data.best || data.sources.map(r => r.i);
    best.forEach(i => { if (order.indexOf(i) < 0 && rows.get(i) && rows.get(i).ok) { order.push(i); shown[i] = true; } });
  };
  const busy = () => loading || checksLeft > 0 || Array.from(rows.values()).some(r => r.checking);
  const render = () => {
    if (mine !== route || pressing) return;
    const all = best.map(i => rows.get(i)).filter(Boolean);
    const sides = Array.from(new Set(all.map(r => r.side).filter(s => s && s !== '-')));
    const onSide = r => sideFilter === 'all' || r.side === sideFilter;
    const selected = playback && playback.revision === revision ? activeSourceIdx : null;
    const working = busy();
    let top = order.map(i => rows.get(i));
    // Nothing passed: something to try beats an empty page. Replays and episodes are never checked.
    if (!top.length && !working) top = all.filter(r => !r.hidden);
    if (selected !== null && rows.get(selected) && top.indexOf(rows.get(selected)) < 0) top = top.concat(rows.get(selected));
    const rest = all.filter(r => top.indexOf(r) < 0 && onSide(r));
    top = top.filter(onSide);
    const good = all.filter(r => r.ok && onSide(r)).length;
    const text = problem ? problem : loading && !all.length ? 'Finding streams…'
      : working ? (good ? `${good} working · still checking` : `Checking ${all.length} streams…`)
      : isLive && good ? `${good} working` : '';
    const sorted = top.map(r => r.i).join() === best.filter(i => shown[i] && onSide(rows.get(i))).join();
    const next = (isLive && (all.length > 1 || working) ? `<button type="button" class="btn watch" data-act="watch"${all.length ? '' : ' disabled'}>▶ Watch ${sideFilter === 'all' ? 'now' : esc(sideFilter.toLowerCase()) + ' broadcast'}</button>` : '')
      + (sides.length > 1 ? `<div class="bar" style="margin:10px 0 0">${['all'].concat(sides).map(s => `<button type="button" class="btn${sideFilter === s ? ' on' : ''}" data-act="side" data-side="${esc(s)}" aria-pressed="${sideFilter === s}">${s === 'all' ? 'All' : esc(s)}</button>`).join('')}</div>` : '')
      + `<div class="note" role="status"><span>${esc(text)}</span>${!working && good > 1 && !sorted ? '<button type="button" class="link" data-act="sort">Best first</button>' : ''}</div>`
      + (top.length ? `<div class="list">${top.map(r => line(r, selected)).join('')}</div>`
        : working ? '' : `<div class="list">${empty(problem ? 'Streams unavailable' : 'No streams yet', problem ? '' : isLive ? 'They usually appear close to the start.' : 'Nothing to play here right now.')}</div>`)
      + (showFailed && rest.length ? `<h2 class="sec">Other streams<span>not checked, or not working</span></h2><div class="list">${rest.map(r => line(r, selected)).join('')}</div>` : '')
      + `<div class="foot">${rest.length ? `<button type="button" class="btn" data-act="failed">${showFailed ? 'Hide' : 'Show'} ${rest.length} more</button>` : ''}<button type="button" class="btn" data-act="refresh"${loading ? ' disabled' : ''}>Refresh</button>${isLive && !HOSTED ? `<button type="button" class="btn push" data-act="backup" aria-pressed="${backupEnabled}">Backup ${backupEnabled ? 'on' : 'off'}</button>` : ''}</div>`;
    if (next !== markup) view.innerHTML = markup = next;
  };
  // The hosted page checks a few sources per request, since its server does nothing between requests.
  const runChecks = async (pending, current) => {
    const batches = [];
    for (let k = 0; k < pending.length; k += 4) batches.push(pending.slice(k, k + 4));
    checksLeft = batches.length;
    const worker = async () => {
      while (batches.length && mine === route && current === request) {
        if (!wantAll && Array.from(rows.values()).filter(r => r.ok && cls(r) === 'ok').length >= 8) { batches.length = 0; checksLeft = 0; break; }
        const batch = batches.shift();
        try {
          const data = await api('api/check?' + query + '&indices=' + batch.join(','));
          if (mine !== route || current !== request) return;
          settle(data);
        } catch (e) {}
        checksLeft = batches.length; render();
      }
    };
    await Promise.all([worker(), worker()]);
    if (current === request) { checksLeft = 0; render(); }
  };
  const load = async (force = false) => {
    if (mine !== route) return;
    clearTimeout(timer);
    const current = ++request;
    if (force) { loading = true; version = 0; }
    render();
    let data;
    try {
      // With `since`, the server answers when a row changes and sends only the rows that did.
      data = await api('api/sources?' + query + (force ? '&refresh=1' : '') + (version ? '&since=' + version + '&revision=' + revision : '') + (wantAll ? '&all=1' : ''));
      if (mine !== route || current !== request) return;
      settle(data); problem = ''; loading = !!data.loading;
    } catch (err) {
      if (mine !== route || current !== request) return;
      problem = 'Could not load streams. ' + err.message; loading = false;
    }
    if (data && data.pending && data.pending.length) { runChecks(data.pending, current); return; }
    render();
    if (!problem && busy()) timer = setTimeout(load, version ? 250 : 2000);
  };
  const release = () => { if (pressing) { pressing = false; setTimeout(render, 0); } };
  // Hold the last render while a finger is down so the tap still lands on the same button.
  view.onpointerdown = () => { pressing = true; };
  view.onpointerup = view.onpointercancel = view.onpointerleave = release;
  viewActions = {
    refresh: () => load(true),
    recheck: () => load(),
    redraw: () => render(),
    sort: () => { order = best.filter(i => shown[i]); render(); },
    watch: el => play(query, 'auto', el, isLive),
    side: el => { sideFilter = el.getAttribute('data-side') || 'all'; render(); },
    failed: () => { showFailed = !showFailed; if (showFailed && !wantAll && isLive) { wantAll = true; load(); } render(); },
    backup: () => { backupEnabled = !backupEnabled; writePreference('backup', backupEnabled ? '1' : '0'); render(); },
  };
  load();
}
async function play(query, i, button, isLive = true, revision, key) {
  stop(); activeSourceIdx = i;
  Array.prototype.forEach.call(view.querySelectorAll('.row'), el => el.classList.remove('active'));
  button.classList.add('active');
  const auto = i === 'auto';
  say(auto ? 'Picking the best stream…' : 'Opening ' + ((button.querySelector('.t') || {}).textContent || 'source') + '…');
  const side = auto && sideFilter !== 'all' ? '&side=' + encodeURIComponent(sideFilter.toLowerCase()) : '';
  const path = 'api/play?' + query + '&i=' + i + side + (revision ? '&revision=' + revision : '') + (key ? '&key=' + key : '')
    + (isLive && !backupEnabled ? '&backup=0' : '');
  const session = playback = {path, isLive, revision, auto, cap: auto ? savedCap() : 0, slow: 0, retries: 0, source: auto ? undefined : i, openedAt: Date.now(), userPaused: false, restarting: false};
  try {
    const hlsLoad = browserHls();
    const data = await api(playPath(session));
    if (playback !== session) return;
    chose(session, data);
    session.url = data.url;
    session.tvUrl = data.tv_url;
    session.note = data.note; session.meta = data.meta;
    session.merged = !!data.merged;
    report('open', {auto: auto, cap: session.cap || 0, merged: session.merged});
    const progressive = /\.(mp4|m4v|webm|mkv)([?#]|$)/i.test(data.url);
    session.progressive = progressive;
    if (data.subtitles) {
      let track = video.querySelector ? video.querySelector('track') : null;
      if (!track && video.appendChild) {
        track = document.createElement('track');
        track.kind = 'subtitles'; track.label = 'Subtitles'; track.srclang = 'en'; track.default = true;
        video.appendChild(track);
      }
      if (track) track.src = data.subtitles;
    } else if (video.querySelectorAll) Array.prototype.forEach.call(video.querySelectorAll('track'), t => video.removeChild(t));
    if (progressive) video.src = streamUrl(session);
    else {
      const Hls = await hlsLoad;
      if (playback !== session) return;
      if (Hls && Hls.isSupported()) { session.Hls = Hls; startHls(session); }
      else if (nativeHls()) video.src = streamUrl(session);
      else { say('This browser cannot play HLS video.'); return; }
    }
    jumpLiveBtn.style.display = isLive && !progressive ? 'inline-flex' : 'none';
    // The hosted server is not in the house: there, the browser's own AirPlay picker sends the stream.
    castBtn.style.display = !HOSTED || typeof video.webkitShowPlaybackTargetPicker === 'function' ? 'inline-flex' : 'none';
    session.subtitles = data.subtitles || '';
    session.title = ((button.querySelector('.t') || {}).textContent || '').trim();
    playerWrap.style.display = 'block';
    requestPlayback(session);
    scrollTo(0, 0);
  } catch (e) {
    if (playback === session) { say(e.message + ' Try another source.'); if (viewActions.recheck) viewActions.recheck(); }
  }
}
video.addEventListener('error', () => {
  if (!playback || !playback.url || hls || !video.error) return;
  if (video.error.code === MediaError.MEDIA_ERR_NETWORK) retryPlayback(playback, true);
  else say('The player stopped. Try another source.');
});
video.addEventListener('pause', () => {
  if (!playback || !playback.started || playback.restarting || video.ended || video.error) return;
  playback.userPaused = true;
  cancelRetry(playback);
});
video.addEventListener('play', () => {
  if (!playback) return;
  playback.userPaused = false;
  watchPlayback(playback);
});
video.addEventListener('playing', () => {
  if (!playback || !playback.url) return;
  playback.started = true;
  playback.userPaused = false;
  cancelRetry(playback);
  watchPlayback(playback);
  playback.buffering = false; sayPlaying();
});
// What the player saw. On your own computer: for sports --report, by a pixel request, which works on old TVs.
// On the hosted page: batched, without addresses, to api/telemetry.
var reportBudget = 120, stallStart = 0;
function streamFacts() {
  var b = video.buffered, ahead = 0;
  try { for (var k = 0; b && k < b.length; k++) if (b.start(k) <= video.currentTime + .5 && b.end(k) >= video.currentTime) ahead = b.end(k) - video.currentTime; } catch (e) {}
  var facts = {ahead: Math.round(ahead * 10) / 10};
  if (playback && playback.source !== undefined) facts.source = playback.source;
  if (playback && playback.height) facts.height = playback.height;
  if (hls && isFinite(hls.latency) && hls.latency > 0) facts.behind = Math.round(hls.latency * 10) / 10;
  if (hls && isFinite(hls.bandwidthEstimate)) facts.kbps = Math.round(hls.bandwidthEstimate / 1000);
  if (typeof video.getVideoPlaybackQuality === 'function') facts.dropped = video.getVideoPlaybackQuality().droppedVideoFrames;
  return facts;
}
function report(kind, data) {
  if (HOSTED) { tReport(kind, data || {}); return; }
  if (reportBudget-- <= 0 || typeof Image !== 'function') return;
  var ua = navigator.userAgent || '';
  var body = {kind: 'client_' + kind, device: smartTv() ? 'tv' : /iPhone|iPad/.test(ua) ? 'ios' : /Android/.test(ua) ? 'android' : 'desktop',
    airplay: typeof wireless === 'function' && !!wireless(), live: !!(playback && playback.isLive), player: hls ? 'hls.js' : 'native', ua: ua.slice(0, 160)};
  for (var k in data || {}) body[k] = data[k];
  new Image().src = 'api/telemetry?e=' + encodeURIComponent(JSON.stringify(body));
}
function tUuid() {
  try { if (window.crypto && crypto.randomUUID) return crypto.randomUUID(); } catch (e) {}
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = Math.random() * 16 | 0;
    return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
  });
}
function tBrowserBucket() {
  const ua = (navigator && navigator.userAgent) || '';
  if (/iPhone|iPad|iPod/.test(ua)) return 'ios-safari';
  if (/Android/.test(ua) && /Chrome\//.test(ua)) return 'android-chrome';
  if (/Firefox\//.test(ua)) return 'desktop-firefox';
  if (/Chrome\//.test(ua) && !/Edg\//.test(ua)) return 'desktop-chrome';
  if (/Safari\//.test(ua) && !/Chrome|Chromium|Android/.test(ua)) return 'desktop-safari';
  return 'other';
}
function tNetInfo() {
  const info = {online: navigator.onLine !== false};
  try {
    const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    if (conn) {
      if (conn.effectiveType) info.net_type = conn.effectiveType;
      if (typeof conn.downlink === 'number' && isFinite(conn.downlink)) info.downlink_mbps = conn.downlink;
      if (typeof conn.rtt === 'number' && isFinite(conn.rtt)) info.rtt_ms = Math.round(conn.rtt);
      if (typeof conn.saveData === 'boolean') info.save_data = conn.saveData;
    }
  } catch (e) {}
  return info;
}
const tSessionId = tUuid();
const tBrowser = tBrowserBucket();
let tQueue = [], tFlushTimer = null;
function tFlush(useBeacon) {
  try {
    if (!tQueue.length) return;
    const batch = tQueue.splice(0, 30);
    const body = JSON.stringify({session_id: tSessionId, browser: tBrowser, net: tNetInfo(), events: batch});
    if (useBeacon && navigator.sendBeacon) {
      const blob = new Blob([body], {type: 'application/json'});
      if (navigator.sendBeacon('api/telemetry', blob)) return;
    }
    if (window.fetch) {
      fetch('api/telemetry', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: body,
        keepalive: !!useBeacon,
        credentials: 'same-origin'
      }).catch(() => {});
    }
  } catch (e) {}
}
function tEmit(event, data, now) {
  try {
    const s = playback || {}, meta = s.meta || {};
    if (tQueue.length >= 60) tQueue.shift();
    tQueue.push(Object.assign({event: event, data: data || {}}, tNetInfo(), {provider: meta.provider, kind: meta.kind,
      quality: s.height ? s.height + 'p' : '', source_hash: meta.source_hash}));
    if (now) tFlush(false);
    else if (!tFlushTimer) tFlushTimer = setInterval(() => tFlush(false), 15000);
  } catch (e) {}
}
// The hosted table has fixed event names and fields.
function tReport(kind, d) {
  const s = playback || {}, index = typeof s.source === 'number' ? s.source : undefined;
  if (kind === 'open') tEmit('play_start', {source_index: index, is_live: !!s.isLive});
  else if (kind === 'start') tEmit('first_frame', {ttff_ms: Math.round(d.seconds * 1000), bandwidth_kbps: d.kbps, source_index: index});
  else if (kind === 'stall') tEmit('stall', {ms: Math.round(d.seconds * 1000), buffered_ahead_s: d.ahead, current_time_s: d.at, recovery_step: 'recovered'});
  else if (kind === 'jump') tEmit('stall', {ms: 0, current_time_s: d.at, reason: 'jump ' + d.seconds + ' s'});
  else if (kind === 'reconnect' || kind === 'lighter') tEmit('failover', {from_index: index, reason: kind + ' ' + (d.why || '')}, true);
  else if (kind === 'hls_error') tEmit('hls_error', {error_type: d.type, error_details: d.details, http_status: d.status || 0, fatal: true, source_index: index}, true);
  else if (kind === 'error') tEmit('play_error', {error_type: 'media_' + d.code, reason: d.message, source_index: index}, true);
  else if (kind === 'summary') tEmit('session_summary', {watch_s: d.watched, stall_count: d.stalls, stall_ms: Math.round(d.stalled * 1000), avg_kbps: d.kbps, failover_count: d.reconnects});
}
if (HOSTED) {
  const changed = () => tEmit('network_change', {}, navigator.onLine === false);
  window.addEventListener('online', changed); window.addEventListener('offline', changed);
  const connection = navigator.connection;
  if (connection && connection.addEventListener) connection.addEventListener('change', changed);  // effectiveType, downlink
}
if (window.addEventListener) window.addEventListener('pagehide', () => { summarize(playback); if (HOSTED) tFlush(true); });
// One line per play: how long it ran, how often and how long it stalled, and how often it had to reconnect.
function summarize(session) {
  if (!session || !session.started || session.summed) return;
  session.summed = true;
  report('summary', Object.assign({watched: Math.round((Date.now() - session.openedAt) / 1000), stalls: session.stallCount || 0,
    stalled: Math.round((session.stalledFor || 0) * 10) / 10, jumps: session.jumps || 0, reconnects: session.reconnects || 0}, streamFacts()));
}
// The picture should advance one second per second. Anything else, unasked, is a jump: back is a repeat, forward is missed play.
var lastTick = null, seekAsked = 0;
for (const event of ['pointerdown', 'touchstart', 'keydown']) video.addEventListener(event, () => { seekAsked = Date.now(); });
video.addEventListener('timeupdate', function () {
  var now = Date.now(), at = video.currentTime, last = lastTick;
  lastTick = playback && playback.started && !video.paused ? {now: now, at: at, session: playback} : null;
  if (!last || !lastTick || last.session !== playback || now - seekAsked < 3000) return;
  var moved = at - last.at, passed = (now - last.now) / 1000 * (video.playbackRate || 1);
  if (moved < -.5 || moved > passed + 1.5) {
    playback.jumps = (playback.jumps || 0) + 1;
    report('jump', Object.assign({seconds: Math.round((moved - Math.max(0, passed)) * 10) / 10, at: Math.round(at)}, streamFacts()));
  }
  if (playback.isLive && now - (playback.healthAt || playback.openedAt) > 60000) {
    playback.healthAt = now;
    if (!HOSTED) report('health', Object.assign({stalls: playback.stallCount || 0, jumps: playback.jumps || 0}, streamFacts()));
  }
});
video.addEventListener('loadstart', function () { if (playback && !playback.asked) playback.asked = Date.now(); });
video.addEventListener('playing', function () {
  if (!playback) return;
  if (playback.asked && !playback.reportedStart) { playback.reportedStart = true; report('start', Object.assign({seconds: (Date.now() - playback.asked) / 1000}, streamFacts())); }
  if (stallStart) { var waited = (Date.now() - stallStart) / 1000; stallStart = 0; if (waited > 1) {
    playback.stallCount = (playback.stallCount || 0) + 1; playback.stalledFor = (playback.stalledFor || 0) + waited;
    report('stall', Object.assign({seconds: waited, at: Math.round(video.currentTime)}, streamFacts()));
    if (playback.auto) {
      playback.stalls = (playback.stalls || []).filter(function (t) { return Date.now() - t < 120000; }).concat(Date.now());
      // A pause while the server changes source says nothing about this connection.
      if (playback.stalls.length >= (playback.merged ? 4 : 2)) { playback.stalls = []; lighten(playback, 'stalls'); }
    }
  } }
});
video.addEventListener('waiting', function () { if (playback && playback.started && !stallStart) stallStart = Date.now(); });
video.addEventListener('error', function () {
  if (playback && video.error) report('error', {code: video.error.code, message: String(video.error.message || '').slice(0, 120)});
});
for (const event of ['waiting', 'stalled']) {
  video.addEventListener(event, () => {
    if (!playback || !playback.url || playback.userPaused || playback.retryTimer || playback.resolving) return;
    // `stalled` only means the download paused, often with plenty buffered.
    if (event === 'waiting' && playback.started) { say('Buffering…'); playback.buffering = true; }
    if (!playback.stallTimer) watchPlayback(playback);
  });
}
video.addEventListener('loadedmetadata', () => {
  if (!playback) return;
  // Whenever an episode or replay loads again (a dropped connection, play pressed after a stall, a switch
  // to AirPlay), go back to where it was, never to the start.
  const at = playback.resumeAt > 0 ? playback.resumeAt : (!playback.isLive && playback.position > 1 ? playback.position : 0);
  delete playback.resumeAt;
  if (at > 0 && Math.abs(video.currentTime - at) > 1) video.currentTime = at;
});
video.addEventListener('timeupdate', () => {
  if (!playback || !playback.url || video.paused || video.currentTime === playback.position) return;
  playback.position = video.currentTime;
  if (playback.buffering) { playback.buffering = false; sayPlaying(); }
  if (playback.retryTimer && !playback.probing) cancelRetry(playback);
  watchPlayback(playback);
  if (playback.retries) {
    if (playback.healthySince == null) playback.healthySince = video.currentTime;
    if (video.currentTime - playback.healthySince >= 15) playback.retries = 0;
  }
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) watchPlayback(playback); });
function playbackTargetChanged() {
  const session = playback;
  if (!session || !session.url || hls) return;
  clearTimeout(session.stallTimer); session.stallTimer = null;
  const wanted = streamUrl(session);
  if (video.getAttribute('src') === wanted) return;
  // Hand the TV an address it can reach; it resumes at the live edge, or where a replay was.
  if (!session.isLive && video.currentTime > 0) session.resumeAt = video.currentTime;
  session.restarting = true;
  try { video.src = wanted; } finally { session.restarting = false; }
  requestPlayback(session);
}
video.addEventListener('webkitcurrentplaybacktargetiswirelesschanged', playbackTargetChanged);
if (video.remote && video.remote.addEventListener) {
  video.remote.addEventListener('connect', playbackTargetChanged);
  video.remote.addEventListener('disconnect', playbackTargetChanged);
}
document.addEventListener('click', ev => {
  let el = ev.target;
  while (el && (!el.getAttribute || !el.getAttribute('data-act'))) el = el.parentNode;
  if (!el) return;
  const act = el.getAttribute('data-act');
  if (act === 'play') { play(el.getAttribute('data-q'), +el.getAttribute('data-i'), el, el.getAttribute('data-live') !== '0', el.getAttribute('data-rev') || undefined, el.getAttribute('data-key') || undefined); return; }
  if (act === 'back') { if (route > 1) history.back(); else location.hash = '#/'; return; }
  if (act === 'live') { jumpLive(); return; }
  if (act.indexOf('cast') === 0) { castAction(act, el); return; }
  if (act === 'retry') { go(); return; }
  if (viewActions[act]) viewActions[act](el, ev);
});
function go() {
  route++; clearTimeout(timer); say('');
  const hash = location.hash;
  if (lastHash !== null && lastHash !== hash && isList(lastHash)) scrollPos.set(lastHash, window.scrollY || 0);
  lastHash = hash;
  const parts = hash.replace(/^#\/?/, '').split('/');
  const detail = ['game', 'channel', 'replay'].includes(parts[0]);
  if (detail || !scrollPos.has(hash)) scrollTo(0, 0);
  if (parts[0] === 'tv') return tvList();
  if (parts[0] === 'replays') return replaysView(parts[1]);
  if (parts[0] === 'search') return searchView(parts[1] ? dec(parts[1]) : '');
  if (parts[0] === 'league') return sports(parts[1], parts[2]);
  if (parts[0] === 'game') return sources('league=' + parts[1] + '&game=' + parts[2] + (parts[3] ? '&day=' + parts[3] : ''), titles.get(parts[1] + '/' + parts[2]) || 'Sources', 'sports', true);
  if (parts[0] === 'channel') { const name = dec(parts[1]); return sources('channel=' + parts[1], name, 'tv', (channelMap && channelMap.get(name) || {}).group !== 'shows'); }
  if (parts[0] === 'replay') return sources('replay=' + parts[1], dec(parts[2] || 'Replay'), 'replays', false);
  return sports();
}
function focusables() {
  return Array.from(document.querySelectorAll('header a, header button, main a, main button, main input, video'))
    .filter(el => el.tabIndex !== -1 && (el.offsetWidth || el.offsetHeight || el === document.activeElement));
}
function moveFocus(key) {
  const items = focusables();
  if (!items.length) return;
  const current = document.activeElement;
  if (!items.includes(current)) { items[0].focus(); return; }
  const box = current.getBoundingClientRect();
  const cx = box.left + box.width / 2, cy = box.top + box.height / 2;
  let best = null, bestScore = Infinity;
  for (const el of items) {
    if (el === current) continue;
    const rect = el.getBoundingClientRect();
    const dx = rect.left + rect.width / 2 - cx, dy = rect.top + rect.height / 2 - cy;
    if (key === 'ArrowUp' && dy >= -4) continue;
    if (key === 'ArrowDown' && dy <= 4) continue;
    if (key === 'ArrowLeft' && dx >= -4) continue;
    if (key === 'ArrowRight' && dx <= 4) continue;
    const primary = key === 'ArrowLeft' || key === 'ArrowRight' ? Math.abs(dx) : Math.abs(dy);
    const secondary = key === 'ArrowLeft' || key === 'ArrowRight' ? Math.abs(dy) : Math.abs(dx);
    const score = primary + secondary * 2;
    if (score < bestScore) { bestScore = score; best = el; }
  }
  if (!best) return;
  best.focus();
  best.scrollIntoView({block: 'nearest', inline: 'nearest'});
}
addEventListener('keydown', event => {
  const typing = event.target.tagName === 'INPUT' || event.target.tagName === 'TEXTAREA';
  const back = event.key === 'Escape' || event.key === 'GoBack' || event.keyCode === 461 || event.keyCode === 10009;
  if (back) {
    const button = document.getElementById('back');
    if (button && button.style.display !== 'none') { event.preventDefault(); if (route > 1) history.back(); else location.hash = '#/'; }
    return;
  }
  if (!typing && !event.metaKey && !event.ctrlKey && !event.altKey) {
    if (event.key === '/') { event.preventDefault(); location.hash = '#/search'; return; }
    if (event.key >= '1' && event.key <= '9') {
      const rows = view.querySelectorAll('.row');
      const target = rows[Number(event.key) - 1];
      if (target) { event.preventDefault(); target.click(); return; }
    }
  }
  if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown' && event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  if (typing && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) return;
  if (event.target === video && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) return;
  event.preventDefault();
  moveFocus(event.key);
});
function renderRoute() {
  Promise.resolve().then(go).catch(() => say('Sports CLI could not open this page. Try reloading or choosing another tab.'));
}
addEventListener('hashchange', renderRoute); renderRoute();
</script></body></html>
'''


def page_script():
    """The page's own script, which scripts/build-tv-compat.sh translates for old TV browsers."""
    return re.search(r'<script>\n(.*)</script>', PAGE, re.S).group(1)
