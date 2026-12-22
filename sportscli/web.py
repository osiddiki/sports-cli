"""Web page for browsing games and TV channels and playing in the browser.

Locally, every request path starts with a secret token so only people given the link can use it.
The hosted public app serves the same page at / with no login. Streams play through /p/, which
fetches each playlist and segment with the headers the source needs (a browser cannot send
Referer itself) and rewrites playlist links to come back through the same proxy.
"""
from __future__ import annotations

import base64
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import hmac
import html
import http.client
import http.cookies
import http.server
import ipaddress
import json
import os
import pathlib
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

from . import app, checks, hosteddb, ppv, providers, relay, remote, replays, smart_search, telemetry, tv, webauth

PORT = 8765
MIN_VISIBLE = 5
CHANNEL_TTL = 600
PROXY_LIMIT = 8000
TICKET_SECONDS = 14400
MAX_TICKET_CHARS = 6000
TICKET_BYTES = 16384
URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')
TOKEN_TEXT = re.compile(r'[A-Za-z0-9_-]{8,128}')
COMPRESSIBLE_ROUTES = {'api/leagues', 'api/games', 'api/channels', 'api/sources', 'api/replays', 'api/search'}
PUBLIC = 'public'
SESSION = 'session'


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
    Api('api/play', SESSION, lambda web, query: web.play(query)),
    Api('api/app/view', SESSION, lambda web, query: web.screen().view()),
    Api('api/app/key', SESSION, lambda web, query: web.screen().key(query['k'], query.get('text'))),
    Api('api/app/exit', SESSION, lambda web, query: web.screen().exited(int(query.get('code', 0)))),
)
# The public hosted page is browse and play only. The shared terminal screens
# (Settings, add-on URL, ad detector, phone server) stay on the passworded --web link.
_REMOTE_API = frozenset({'api/app/view', 'api/app/key', 'api/app/exit'})
_HOSTED_API = tuple(api for api in _API if api.name not in _REMOTE_API)
_API_HANDLERS = {api.name: api.handler for api in _API}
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
        Route('GET', f'/{token}/p/', SESSION, 'prefix'),
    ]
    routes.extend(Route('GET', f'/{token}/{api.name}', api.access, 'exact') for api in _API)
    routes.append(Route('GET', f'/{token}/api/telemetry', SESSION, 'exact'))
    routes.append(Route('POST', f'/{token}/api/telemetry', SESSION, 'exact'))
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
    table = hosted_routes(token) if public_host else password_routes(token)
    for route_method, route_path, access, kind in table:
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


def password_transport_ok(client_host, forwarded_proto, behind_proxy, bound_loopback):
    """Password mode requires https. A home tunnel must be loopback. A host that overwrites the forwarded proto may opt in."""
    if forwarded_proto != 'https':
        return False
    if behind_proxy:
        return True
    return bound_loopback and webauth.is_loopback(client_host)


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
    """A playback address any host instance can open, without the upstream URL appearing in the path."""
    payload = json.dumps({'u': url, 'h': headers, 'e': exp}, separators=(',', ':'), sort_keys=True).encode()
    compressed = zlib.compress(payload, 9)
    key = _seal_key(secret, b'sports-proxy\0')
    nonce = secrets.token_bytes(16)
    cipher = bytes(left ^ right for left, right in zip(compressed, _keystream(key, nonce, len(compressed))))
    mac = hmac.new(key, b'\x01' + nonce + cipher, hashlib.sha256).digest()
    ticket = base64.urlsafe_b64encode(nonce + mac + cipher).decode().rstrip('=')
    if len(ticket) > MAX_TICKET_CHARS:
        raise ValueError('stream address is too long to proxy')
    return ticket


def open_proxy(ticket, secret, now):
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
    return url, headers


def sign_hosted_session(generation, secret, now):
    exp = int(now) + webauth.SESSION_SECONDS
    body = f'{exp}.{generation}'
    sig = hmac.new(_seal_key(secret, b'sports-session\0'), body.encode(), hashlib.sha256).hexdigest()
    return f's1.{body}.{sig}'


def hosted_session_ok(token, secret, generation, now):
    parts = token.split('.') if isinstance(token, str) else []
    if len(parts) != 4 or parts[0] != 's1' or parts[2] != generation:
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    if exp < now:
        return False
    body = f'{parts[1]}.{parts[2]}'
    want = hmac.new(_seal_key(secret, b'sports-session\0'), body.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts[3], want)


class Listing:
    """The sources for one game or channel and their background check results."""
    def __init__(self, feeds, live=True):
        self.feeds, self.live = feeds, live
        self.checks = {}  # index -> ('checking' | 'OK' | 'n/a' | 'Failed' | 'HTTP n', height, speed)
        self.created = time.monotonic()

    def failed(self, index):
        status = self.checks.get(index, ('',))[0]
        return status == 'Failed' or status.startswith('HTTP ')

    def rows(self):
        def rank(index):
            status, height, speed = self.checks.get(index, ('', None, None))
            group = 0 if status == 'OK' else 2 if self.failed(index) else 1
            return group, app.smoothness(speed) if status == 'OK' else 1, -(height or 0)
        order = sorted(range(len(self.feeds)), key=rank)
        working = [i for i in order if not self.failed(i)]
        # Keep a few sources on screen even when every check failed; something beats nothing.
        shown = set(working) | set([i for i in order if self.failed(i)][:max(0, MIN_VISIBLE - len(working))])
        rows = []
        for index in order:
            feed = self.feeds[index]
            status, height, speed = self.checks.get(index, ('', None, None))
            display = app.describe_feed(feed, {'height': height, 'speed': speed}, status or None)
            rows.append({'i': index, 'name': display.name, 'side': display.side, 'quality': display.quality,
                         'status': display.check, 'detail': display.detail, 'failed': self.failed(index),
                         'hidden': index not in shown, 'ok': status == 'OK'})
        return rows


class Web:
    def __init__(self, config, token, *, stateless=False, proxy_secret='', store=None, public_host=False):
        self.token, self.config = token, config
        self.stateless, self.proxy_secret = stateless, proxy_secret
        self.store = store
        self.public_host = public_host
        self.base_path = '/' if public_host else f'/{token}/'
        self.player = app.App(None, config)
        self.lock = threading.Lock()
        self.listings, self.proxied = {}, OrderedDict()
        self.games, self.channels = {}, (0, [])
        self.replay_games = OrderedDict()
        self.team_index = None
        self.checks = concurrent.futures.ThreadPoolExecutor(6)
        self.remote = None
        self.telemetry_lock = threading.Lock()
        self.telemetry_limiter = telemetry.RateLimiter(max_events=10, window_seconds=10.0)

    def _telemetry_store(self):
        return self.store if self.store is not None and hasattr(self.store, 'record_telemetry') else hosteddb

    def _record_server_telemetry(self, event, *, provider=None, kind=None, quality=None,
                                 source_hash=None, label=None, data=None):
        """Record a bounded server-side proxy/play anomaly without raw URLs or tokens."""
        with self.telemetry_lock:
            if not self.telemetry_limiter.allow():
                return
        cleaned = telemetry.sanitize_event({
            'session_id': 'server-proxy',
            'event': event,
            'provider': provider,
            'kind': kind,
            'quality': quality,
            'source_hash': source_hash,
            'label': label,
            'data': data or {},
        }, source='server')
        if cleaned is None:
            return
        try:
            self._telemetry_store().record_telemetry([cleaned])
        except Exception:
            pass

    def _remember_game(self, league, game):
        with self.lock:
            self.games[(league, game.id)] = game
        if self.store is not None:
            self.store.put_game(league, game)

    def _lookup_game(self, league, game_id):
        with self.lock:
            found = self.games.get((league, game_id))
        if found is not None:
            return found
        if self.store is None:
            return None
        game = self.store.get_game(league, game_id)
        if game is not None:
            with self.lock:
                self.games[(league, game.id)] = game
        return game

    def _remember_replay(self, replay_id, game):
        with self.lock:
            self.replay_games[replay_id] = game
            self.replay_games.move_to_end(replay_id)
            while len(self.replay_games) > 250:
                self.replay_games.popitem(last=False)
        if self.store is not None:
            self.store.put_replay(replay_id, game)

    def _lookup_replay(self, replay_id):
        with self.lock:
            found = self.replay_games.get(replay_id)
        if found is not None:
            return found
        if self.store is None:
            return None
        game = self.store.get_replay(replay_id)
        if game is not None:
            with self.lock:
                self.replay_games[replay_id] = game
                self.replay_games.move_to_end(replay_id)
        return game

    def screen(self):
        """The terminal app's screens for the OpenTUI front end, started on its first request."""
        if self.public_host:
            raise RuntimeError('the public page has no remote screens')
        with self.lock:
            if self.remote is None: self.remote = remote.Remote(self.config)
            return self.remote

    # Directories

    def leagues(self):
        return [{'id': key, 'name': value[0]} for key, value in app.LEAGUES.items()]

    def game_list(self, league, day_str=None):
        try:
            day = dt.date.fromisoformat(day_str) if day_str else app.default_day()
        except ValueError:
            day = app.default_day()
        games = app.get_games(day, league)
        for game in games:
            self._remember_game(league, game)
        return [{'id': game.id, 'title': game.title, 'state': game.state,
                 'start': game.start.isoformat(), 'tv': ', '.join(game.broadcasts)} for game in games]

    def replay_leagues(self):
        return [{'id': key, 'name': value[0]} for key, value in app.LEAGUES.items() if replays.catalogs(key)]

    def replays_list(self, league):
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
            self._remember_replay(rid, game)
            out.append({'id': rid, 'title': game.title, 'day': replays.day_heading(game.date),
                        'count': len(replays.listings_of(game))})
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
            try:
                return lg, app.get_games(day, lg)
            except Exception:
                return lg, []

        games_out = []
        target_leagues = list(plan.leagues) or ['nba', 'nfl', 'nhl']
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(target_leagues)) as pool:
            for lg, games in pool.map(fetch_league, target_leagues):
                for g in games:
                    self._remember_game(lg, g)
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
            channels, _ = tv.directory()
            with self.lock: self.channels = (time.monotonic(), channels)
        return channels

    def channel_list(self):
        return [{'name': channel.name, 'featured': channel.featured, 'group': channel.group,
                 'count': len(channel.sources)}
                for channel in self.directory()]

    def listing(self, query):
        if 'channel' in query:
            name = 'c:' + query['channel']
        elif 'replay' in query:
            name = 'r:' + query['replay']
        else:
            name = f"g:{query['league']}:{query['game']}"
        with self.lock: found = self.listings.get(name)
        stale = found is not None and self.stateless and found.live and (time.monotonic() - found.created > 120)
        if found and not stale and (query.get('refresh') != '1'): return found
        live = True
        if name.startswith('c:'):
            channel = next((item for item in self.directory() if item.name == query['channel']), None)
            if channel is None: raise KeyError('channel not found; reload the channel list')
            if channel.group == 'shows':
                live = False
            feeds = []
            for source in channel.sources:
                metadata = {'referer': source.referer} if source.referer else {}
                if source.kind == 'asset':
                    metadata['subtitle'] = source.subs or ''
                feeds.append(app.Feed(source.provider, source.label, url=source.url, kind=source.kind,
                                      headers=dict(source.headers), metadata=metadata))
        elif name.startswith('r:'):
            live = False
            game = self._lookup_replay(query['replay'])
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
            game = self._lookup_game(query['league'], query['game'])
            if game is None: raise KeyError('unknown game; reload the schedule')
            feeds, _ = app.fetch_feeds(game, dict(self.config), timeout=6 if self.stateless else None)
            feeds = [feed for feed in feeds if feed.kind != 'web']
        found = Listing(feeds, live=live)
        with self.lock:
            self.listings[name] = found
            if len(self.listings) > 40: self.listings.pop(next(iter(self.listings)))
        if live:
            if self.stateless:
                self._hydrate_checks(found)
            else:
                for index, feed in enumerate(feeds[:80]):
                    if feed.kind in ('ppv', 'sf', 'direct', 'candidate'):
                        found.checks[index] = ('checking', None, None)
                        self.checks.submit(self.check, found, index)
        return found

    def _hydrate_checks(self, found):
        if self.store is None or not hasattr(self.store, 'get_checks'):
            return
        hashes = {index: checks.key(feed) for index, feed in enumerate(found.feeds[:80])}
        cached = self.store.get_checks(hashes.values())
        for index, digest in hashes.items():
            if digest in cached:
                found.checks[index] = cached[digest]

    def _pending_indices(self, found):
        """Indices needing client-driven checks in stateless mode, fastest kinds first."""
        if not found.live:
            return []
        priority = {'ppv': 0, 'sf': 1, 'direct': 2, 'candidate': 3}
        pending = [
            (priority[feed.kind], index)
            for index, feed in enumerate(found.feeds[:60])
            if feed.kind in priority and index not in found.checks
        ]
        pending.sort()
        return [index for _, index in pending]

    def sources_payload(self, query):
        found = self.listing(query)
        payload = {'sources': found.rows()}
        if self.stateless and found.live:
            self._hydrate_checks(found)
            payload['sources'] = found.rows()
            payload['pending'] = self._pending_indices(found)
        return payload

    def check_batch(self, query):
        """Check up to 6 sources synchronously in a stateless-friendly batch and persist verdicts."""
        found = self.listing(query)
        raw_indices = str(query.get('indices', '')).split(',')
        batch = []
        for token in raw_indices:
            token = token.strip()
            if not token.isdigit():
                continue
            idx = int(token)
            if 0 <= idx < len(found.feeds) and idx not in batch:
                batch.append(idx)
            if len(batch) >= 6:
                break
        if batch:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = [pool.submit(self.check, found, idx) for idx in batch]
                concurrent.futures.wait(futures, timeout=12)
            if self.store is not None and hasattr(self.store, 'put_checks'):
                entries = {}
                for idx in batch:
                    verdict = found.checks.get(idx)
                    if verdict and verdict[0] not in ('', 'checking', 'n/a'):
                        entries[checks.key(found.feeds[idx])] = verdict
                if entries:
                    self.store.put_checks(entries)
        return {'sources': found.rows(), 'checked': batch}

    def check(self, found, index):
        try:
            result = app.quick_probe_feed(found.feeds[index])
            found.checks[index] = ('OK', result.get('height'), result.get('speed')) if result else ('n/a', None, None)
        except urllib.error.HTTPError as exc:
            found.checks[index] = (f'HTTP {exc.code}', None, None)
        except Exception:  # noqa: BLE001 - providers fail in many ways
            found.checks[index] = ('Failed', None, None)

    # Playback

    def play(self, query):
        found = self.listing(query)
        index = int(query['i'])
        feed = found.feeds[index]
        s_hash = telemetry.source_hash(feed.url)
        quality = str(app.listed_height(feed) or '') + 'p' if app.listed_height(feed) else ''
        meta = {'provider': feed.source, 'kind': feed.kind, 'quality': quality, 'source_hash': s_hash}
        if feed.kind == 'asset':
            options = app.mpv_command('', cache=self.player.cache)[1:-2]
            return {'url': feed.url, 'note': '', 'mpv': options,
                    'subtitles': feed.metadata.get('subtitle', ''), 'meta': meta}
        use_backup = found.live and query.get('backup') != '0' and not self.stateless
        backups = self.backups(found, index) if use_backup else []
        pool = concurrent.futures.ThreadPoolExecutor(len(backups)) if backups else None
        pending = [(pool.submit(self.player.resolve_feed, found.feeds[i]), found.feeds[i]) for i in backups] if pool else []
        started = time.monotonic()
        try:
            url, headers = self.player.resolve_feed(feed)
            if self.stateless and not providers.public_url(url, any_port=True, require_dns=True):
                raise RuntimeError('This source stays on the computer that runs Sports CLI.')
            if pending:
                primary_height = found.checks.get(index, (None, None, None))[1] or app.listed_height(feed)
                backup_heights = {id(found.feeds[i]): found.checks.get(i, (None, None, None))[1] for i in backups}
                url, headers = self.player.merge_backup(
                    url, headers, pending, primary_height=primary_height, backup_heights=backup_heights)
        except Exception as exc:
            found.checks[index] = ('Failed', None, None)
            self._record_server_telemetry(
                'play_server_error',
                provider=feed.source, kind=feed.kind, quality=quality, source_hash=s_hash,
                data={'reason': str(exc) or type(exc).__name__,
                      'elapsed_ms': int((time.monotonic() - started) * 1000)})
            raise RuntimeError(f'Source unavailable: {exc}') from exc
        finally:
            if pool: pool.shutdown(wait=False, cancel_futures=True)
        note = self.player.stream_notes.pop(url, '').strip()
        # The terminal front end starts mpv itself; give it the same cache, retry and stall options as the app.
        options = app.mpv_command('', cache=self.player.cache)[1:-2]
        return {'url': self.register(url, headers, '.m3u8', allow_local=True), 'note': note, 'mpv': options, 'meta': meta}

    def backups(self, found, index):
        """Up to two other working sources for the same broadcast side, never mixing home and away."""
        feed = found.feeds[index]
        options = [i for i, item in enumerate(found.feeds) if i != index and not found.failed(i) and item.url != feed.url
                   and (feed.side == 'unknown' or item.side in (feed.side, 'unknown'))]
        options.sort(key=lambda i: app.backup_rank(found.feeds[i], feed, *found.checks.get(i, (None, None, None))))
        return options[:2]

    def _local_relay(self, url):
        local = getattr(getattr(self, 'player', None), 'relay', None)
        return local if local is not None and url.startswith(local.base + '/') else None

    def _ppv_resolver(self, url):
        """The app's PPV helper, only on its configured loopback port."""
        try:
            base = urllib.parse.urlsplit(app.RESOLVER)
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            return False
        if parsed.scheme != (base.scheme or 'http') or parsed.username or parsed.password:
            return False
        if parsed.hostname not in ('127.0.0.1', 'localhost'):
            return False
        return (parsed.port or 80) == (base.port or 38765)

    def _local_target(self, url, *, allow_local=False):
        return allow_local and (self._local_relay(url) is not None or self._ppv_resolver(url))

    def _fetch_ppv(self, url, headers, timeout=20, limit=relay.MAX_SEGMENT):
        """Fetch the allowlisted helper, connecting only to 127.0.0.1. Public redirects use the public client."""
        current = url
        for _ in range(6):
            if self._ppv_resolver(current):
                parts = urllib.parse.urlsplit(current)
                target = (parts.path or '/') + ('?' + parts.query if parts.query else '')
                request_headers = {'User-Agent': relay.UA, 'Accept': '*/*', 'Host': parts.netloc, **(headers or {})}
                connection = http.client.HTTPConnection('127.0.0.1', parts.port or 38765, timeout=timeout)
                try:
                    connection.request('GET', target, headers=request_headers)
                    response = connection.getresponse()
                    data = response.read(limit + 1)
                    status, location = response.status, response.getheader('Location')
                finally:
                    connection.close()
                if len(data) > limit:
                    raise ValueError('response too large')
                if status in (301, 302, 303, 307, 308) and location:
                    current = urllib.parse.urljoin(current, location)
                    continue
                if status >= 400:
                    raise ValueError(f'helper returned HTTP {status}')
                return data
            if providers.public_url(current, any_port=True, require_dns=True):
                return relay._download(current, headers=headers, timeout=timeout, limit=limit)
            raise ValueError('non-public proxy target rejected')
        raise ValueError('too many redirects')

    def register(self, url, headers, suffix, *, allow_local=False):
        if not self._local_target(url, allow_local=allow_local):
            if not providers.public_url(url, any_port=True, require_dns=True):
                raise ValueError('non-public proxy target rejected')
        if getattr(self, 'stateless', False):
            exp = int(time.time()) + TICKET_SECONDS
            ticket = seal_proxy(url, dict(headers or {}), self.proxy_secret, exp)
            return f'{getattr(self, "base_path", None) or ("/" + self.token + "/")}p/{ticket}{suffix}'
        key = hashlib.sha256(json.dumps([url, headers], sort_keys=True).encode()).hexdigest()[:32]
        with self.lock:
            self.proxied[key] = (url, dict(headers))
            self.proxied.move_to_end(key)
            while len(self.proxied) > PROXY_LIMIT:
                self.proxied.popitem(last=False)
        return f'{getattr(self, "base_path", None) or ("/" + self.token + "/")}p/{key}{suffix}'

    def proxy(self, key):
        if getattr(self, 'stateless', False):
            try:
                url, headers = open_proxy(key, self.proxy_secret, time.time())
            except ValueError:
                raise KeyError('stream expired; choose the source again')
        else:
            with self.lock:
                target = self.proxied.get(key)
                if not target: raise KeyError('stream expired; choose the source again')
                self.proxied.move_to_end(key)
            url, headers = target
        s_hash = telemetry.source_hash(url)
        started = time.monotonic()
        local = self._local_relay(url)
        if local is not None:
            data, kind = local.get(url[len(local.base):])
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True), 'application/vnd.apple.mpegurl'
            return data, kind
        if self._ppv_resolver(url):
            try:
                data = self._fetch_ppv(url, headers)
            except Exception as exc:
                self._record_server_telemetry(
                    'proxy_error', provider='ppv-resolver', kind='ppv', source_hash=s_hash,
                    data={'reason': str(exc) or type(exc).__name__,
                          'elapsed_ms': int((time.monotonic() - started) * 1000)})
                raise
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True), 'application/vnd.apple.mpegurl'
            try: return relay.unwrap_segment(data), 'video/mp2t'
            except ValueError: return data, 'application/octet-stream'
        if ppv.available() and ppv.is_ppv_headers(headers):
            try:
                data = ppv.fetch(url, headers, timeout=20)
            except urllib.error.HTTPError as exc:
                self._record_server_telemetry(
                    'proxy_error', provider='ppv', kind='ppv', source_hash=s_hash,
                    data={'http_status': exc.code, 'reason': f'HTTP {exc.code}',
                          'elapsed_ms': int((time.monotonic() - started) * 1000)})
                raise
            except Exception as exc:
                self._record_server_telemetry(
                    'proxy_error', provider='ppv', kind='ppv', source_hash=s_hash,
                    data={'reason': str(exc) or type(exc).__name__,
                          'elapsed_ms': int((time.monotonic() - started) * 1000)})
                raise
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers), 'application/vnd.apple.mpegurl'
            try: return ppv.unwrap_segment(data), 'video/mp2t'
            except ValueError: return data, 'application/octet-stream'
        try:
            data = relay._download(url, headers=headers, timeout=20)
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429, 503) and ppv.available():
                try:
                    data = ppv.fetch(url, headers, timeout=20)
                except Exception as fb_exc:
                    self._record_server_telemetry(
                        'proxy_fallback', provider='upstream', kind='direct', source_hash=s_hash,
                        data={'http_status': exc.code, 'tls_fallback': True, 'tls_fallback_ok': False,
                              'reason': str(fb_exc) or type(fb_exc).__name__,
                              'elapsed_ms': int((time.monotonic() - started) * 1000)})
                    raise
                self._record_server_telemetry(
                    'proxy_fallback', provider='upstream', kind='direct', source_hash=s_hash,
                    data={'http_status': exc.code, 'tls_fallback': True, 'tls_fallback_ok': True,
                          'elapsed_ms': int((time.monotonic() - started) * 1000)})
            else:
                if exc.code in (401, 403, 404, 429) or exc.code >= 500:
                    self._record_server_telemetry(
                        'proxy_error', provider='upstream', kind='direct', source_hash=s_hash,
                        data={'http_status': exc.code, 'reason': f'HTTP {exc.code}',
                              'elapsed_ms': int((time.monotonic() - started) * 1000)})
                raise
        except Exception as exc:
            self._record_server_telemetry(
                'proxy_error', provider='upstream', kind='direct', source_hash=s_hash,
                data={'reason': str(exc) or type(exc).__name__,
                      'elapsed_ms': int((time.monotonic() - started) * 1000)})
            raise
        if data.lstrip()[:7] == b'#EXTM3U':
            return self.rewrite(data.decode('utf8', 'replace'), url, headers), 'application/vnd.apple.mpegurl'
        try: return ppv.unwrap_segment(data), 'video/mp2t'
        except ValueError: return data, 'application/octet-stream'

    def rewrite(self, text, base, headers, *, allow_local=False):
        def link(uri, line):
            target = urllib.parse.urljoin(base, uri.strip())
            playlist = '.m3u8' in urllib.parse.urlsplit(target).path or line.startswith('#EXT-X-STREAM-INF') \
                or line.startswith('#EXT-X-I-FRAME') or line.startswith('#EXT-X-MEDIA')
            return self.register(target, headers, '.m3u8' if playlist else '.ts', allow_local=allow_local)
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


def serve(config, host='0.0.0.0', port=PORT):
    try:
        server, web, links = start(config, host, port)
    except OSError as exc:
        print(f'Cannot listen on port {port}: {exc}. Try --web-port with another number.')
        return 2
    print('Sports CLI web is running. Open one of these on your phone:\n')
    for link in links: print(f'  {link}')
    print('\nThe link is the password; share it only with people you trust. Press Ctrl+C to stop.')
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        server.server_close(); web.close()
    return 0


LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Sign in</title>
<style>body{font:16px system-ui,sans-serif;background:#111;color:#eee;display:grid;place-items:center;min-height:100vh;margin:0}
form{display:grid;gap:12px;width:min(320px,86vw)}input,button{font:inherit;padding:12px;border-radius:8px;border:1px solid #444;background:#222;color:#eee}
button{background:#2a6df4;border:0}.err{color:#ff8080;margin:0}
input:focus,button:focus{outline:3px solid #4aa3ff;outline-offset:2px}
@media (min-width:1200px){body{font-size:22px}form{width:min(480px,70vw)}input,button{padding:16px}}</style></head><body>
<form method="post" action="/login"><h1>Sports</h1>__NOTE__
<input type="password" name="password" placeholder="Password" autocomplete="current-password" autofocus required maxlength="256">
<input type="hidden" name="csrf" value="__CSRF__"><button>Sign in</button></form>
<script>
addEventListener('keydown', event => {
  if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
  const items = [...document.querySelectorAll('input, button')];
  const index = items.indexOf(document.activeElement);
  const next = event.key === 'ArrowDown' ? Math.min(items.length - 1, index + 1) : Math.max(0, index - 1);
  (items[index < 0 ? 0 : next] || items[0]).focus();
  event.preventDefault();
});
</script></body></html>"""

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


def start(config, host='0.0.0.0', port=PORT, *, behind_proxy=False, stateless=False,
          proxy_secret='', directory=None, bind=True, signed_sessions=False,
          public_host=False, store=None):
    """The web page's server, bound but not yet serving, with its Web and its links. Raises OSError.

    bind=False returns a WSGI callable instead of a listening socket, for a function host.
    public_host serves the page at / with no login.
    """
    if (stateless or signed_sessions) and len(proxy_secret) < 16:
        if public_host:
            proxy_secret = hosteddb.proxy_secret()
        if len(proxy_secret) < 16:
            raise OSError('SPORTS_WEB_SECRET is required')
    token = config.get('web_token')
    if not token:
        token = config['web_token'] = secrets.token_urlsafe(12)
        if not public_host:
            app.save_config(config)
    web = Web(config, token, stateless=stateless, proxy_secret=proxy_secret,
              store=store, public_host=public_host)
    auth = webauth.Auth(directory or app.CONFIG.parent)
    gated = auth.enabled and not public_host
    loopback_only = webauth.is_loopback(host)
    if gated and not loopback_only and not behind_proxy:
        web.close()
        raise OSError('a password is set, so the page must stay on this computer behind an HTTPS tunnel: use --web-host 127.0.0.1')

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *args): pass

        def setup(self):
            super().setup(); self.extra = []

        def secure_transport(self):
            """Password mode only talks to a local tunnel that says the browser used https."""
            return password_transport_ok(self.client_address[0], self.headers.get('X-Forwarded-Proto'), behind_proxy, loopback_only)

        def trusted_proxy(self):
            return webauth.is_loopback(self.client_address[0])

        def client_id(self):
            if behind_proxy:
                real = self.headers.get('X-Real-Ip', '').strip()
                try:
                    return str(ipaddress.ip_address(real))
                except ValueError:
                    pass
            forwarded = self.headers.get('CF-Connecting-IP', '').strip()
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
            if signed_sessions:
                if not hosted_session_ok(session, proxy_secret, auth.generation, time.time()):
                    return False
                self.session = session
                return True
            valid, renewed = auth.check_session(session)
            if not valid: return False
            if renewed: self.extra.append(self.cookie(webauth.SESSION_COOKIE, session, webauth.SESSION_SECONDS))
            self.session = session
            return True

        def read_form(self):
            lengths = self.headers.get_all('Content-Length') or ['']
            text = lengths[0]
            length = int(text) if len(lengths) == 1 and text.isascii() and text.isdigit() and len(text) < 8 else -1
            framed = getattr(self, '_framed', False)
            if 'Transfer-Encoding' in self.headers and not framed:
                self.close_connection = True
                self.reply(400, b'Bad request', 'text/plain'); return None
            if length < 0 and framed:
                try: body = self.rfile.read(4097)
                except OSError: body = b''
                if len(body) > 4096:
                    self.reply(413, b'Bad request', 'text/plain'); return None
                return dict(urllib.parse.parse_qsl(body.decode('utf-8', 'replace'), keep_blank_values=True))
            if not 0 <= length <= 4096:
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
            method = self.command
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
            access = route_access(method, path, token, public_host=public_host)
            if method == 'POST' and public_host:
                if not csrf_ok(self.headers):
                    self.close_connection = True
                    return self.reply(403, b'Forbidden', 'text/plain')
                if access is None:
                    self.close_connection = True
                    return self.reply(404, b'Not found', 'text/plain')
            if not gated and not public_host and method == 'POST' and access is None:
                self.close_connection = True
                return self.reply(404, b'Not found', 'text/plain')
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
            if signed_sessions:
                detail = sign_hosted_session(auth.generation, proxy_secret, time.time())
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

        def reply(self, status, body, kind, *, compress=False):
            encoding = None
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
            self.send_header('Cache-Control', 'no-store'); self.send_header('Content-Length', str(len(body)))
            self.send_header('X-Content-Type-Options', 'nosniff'); self.send_header('Referrer-Policy', 'same-origin')
            if gated: self.send_header('X-Frame-Options', 'DENY')
            for header in self.extra:
                name, _, value = header.partition(': ') if header.startswith('Retry-After') else ('Set-Cookie', '', header)
                self.send_header(name, value)
            if self.close_connection: self.send_header('Connection', 'close')
            self.end_headers(); self.wfile.write(body)

        def serve_telemetry_post(self):
            payload = self.read_json_body(telemetry.MAX_BODY_BYTES)
            if payload is None:
                return
            events, err = telemetry.parse_batch(payload)
            if err is not None:
                return self.reply(400, json.dumps({'error': err}).encode(), 'application/json')
            accepted = 0
            if events:
                try:
                    accepted = web._telemetry_store().record_telemetry(events)
                except Exception:
                    accepted = 0
            return self.reply(202, json.dumps({'accepted': accepted}).encode(), 'application/json')

        def serve_telemetry_get(self, query):
            ok, status = telemetry.check_telemetry_token(self.headers)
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
            if event is not None and event not in telemetry.ALLOWED_EVENTS:
                event = None
            session_id = (query.get('session_id') or '').strip() or None
            if session_id is not None and telemetry.SESSION_ID_RE.fullmatch(session_id) is None:
                session_id = None
            store = web._telemetry_store()
            summary = store.telemetry_summary(hours=hours)
            events = store.query_telemetry(hours=hours, event=event, session_id=session_id, limit=limit)
            return self.reply(200, json.dumps({'summary': summary, 'events': events}).encode(), 'application/json')

        def serve(self, method, parts):
            path = parts.path
            prefix = '/' if public_host and not path.startswith(f'/{token}/') and path != f'/{token}' else f'/{token}/'
            if method == 'POST' and path == '/logout':
                return self.serve_logout()
            if method == 'POST' and path == '/login':
                return self.serve_login()
            if method == 'POST' and path[len(prefix):] == 'api/telemetry':
                return self.serve_telemetry_post()
            if method == 'POST':
                return self.reply(404, b'Not found', 'text/plain')
            if path == '/favicon.ico':
                return self.reply(204, b'', 'image/x-icon')
            if public_host and path in ('/', '/login', f'/{token}', f'/{token}/'):
                if path in ('/', f'/{token}/'):
                    return self.serve_app(parts, '/' if path == '/' else f'/{token}/')
                location = '/' + ('?' + parts.query if parts.query else '')
                self.send_response(308)
                self.send_header('Location', location)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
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
                    page = PAGE
                    logout = LOGOUT.replace('__CSRF__', auth.csrf_for(self.session)) if gated else ''
                    page = page.replace('<!--LOGOUT-->', logout)
                    return self.reply(200, page.encode(), 'text/html; charset=utf-8', compress=True)
                if path == 'manifest.json': return self.reply(200, MANIFEST.encode(), 'application/manifest+json')
                if path.startswith('p/'):
                    body, kind = web.proxy(path[2:].split('.')[0])
                    return self.reply(200, body, kind)
                if path == 'api/telemetry':
                    return self.serve_telemetry_get(query)
                handler = (_HOSTED_HANDLERS if public_host else _API_HANDLERS).get(path)
                if handler is None: return self.reply(404, b'Not found', 'text/plain')
                self.reply(200, json.dumps(handler(web, query)).encode(), 'application/json', compress=path in COMPRESSIBLE_ROUTES)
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

    if not bind:
        return wsgi, web, []
    try: server = relay._Server((host, port), Handler)
    except OSError:
        web.close(); raise
    if gated and not behind_proxy and not webauth.is_loopback(server.server_address[0]):
        server.server_close(); web.close()
        raise OSError('a password is set, but the page would listen beyond this computer: use --web-host 127.0.0.1')
    server.daemon_threads = True
    port = server.server_address[1]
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
        proxy_secret=secret, directory=directory, bind=False, signed_sessions=False,
        public_host=True, store=hosteddb.Store())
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
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('192.0.2.1', 9)); found.append(probe.getsockname()[0])
    except OSError:
        pass
    return list(dict.fromkeys(found)) or ['localhost']


MANIFEST = json.dumps({'name': 'Sports CLI', 'short_name': 'Sports', 'display': 'standalone',
                       'background_color': '#0b0d10', 'theme_color': '#0b0d10', 'start_url': '.'})

PAGE = r'''<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Sports">
<link rel="manifest" href="manifest.json">
<title>Sports CLI</title>
<style>
:root{
  --bg:#0a0a0a;
  --surface:#111111;
  --hover:#171717;
  --border:#222222;
  --border-strong:#333333;
  --fg:#ededed;
  --muted:#888888;
  --dim:#5c5c5c;
  --ok:#22c55e;
  --warn:#eab308;
  --bad:#ef4444;
  --ease:cubic-bezier(0.23,1,0.32,1);
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,"Liberation Mono",monospace;
  --sans:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",sans-serif;
}
*{box-sizing:border-box}
a{color:inherit;text-decoration:none}
html{background:var(--bg);color-scheme:dark;-webkit-text-size-adjust:100%}
body{
  margin:0;
  background:var(--bg);
  color:var(--fg);
  font:14px/1.45 var(--sans);
  -webkit-font-smoothing:antialiased;
  text-rendering:optimizeLegibility;
  padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom);
}
header,main{display:block}
header{
  position:sticky;top:0;z-index:2;
  background:var(--bg);
  border-bottom:1px solid var(--border);
}
.hdr{
  max-width:720px;margin:0 auto;padding:0 16px;
  min-height:48px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;
}
header h1{
  font:600 14px/1 var(--mono);letter-spacing:-0.01em;
  margin:0;flex:1;min-width:96px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}
.nav{display:flex;align-items:center;gap:2px}
.nav .tab{
  font:500 13px/1 var(--sans);color:var(--muted);
  background:transparent;border:0;border-radius:6px;
  padding:7px 9px;cursor:pointer;
  transition:color 120ms var(--ease),background-color 120ms var(--ease),transform 120ms var(--ease);
}
.nav .tab:hover{color:var(--fg);background:var(--surface)}
.nav .tab.on{color:var(--fg);background:var(--hover)}
.nav .tab:active,button:active,.chip:active{transform:scale(0.98)}
button,.chip{
  display:inline-flex;align-items:center;justify-content:center;gap:5px;
  font:500 13px/1.2 var(--sans);color:var(--fg);
  background:var(--surface);border:1px solid var(--border);border-radius:6px;
  padding:6px 10px;cursor:pointer;
  transition:color 120ms var(--ease),background-color 120ms var(--ease),border-color 120ms var(--ease),transform 120ms var(--ease);
}
button:hover,.chip:hover{border-color:var(--border-strong);background:var(--hover)}
.chip{font:500 12px/1.2 var(--mono);color:var(--muted);padding:6px 8px}
.chip.on,button.on{background:var(--fg);border-color:var(--fg);color:var(--bg)}
.chip.on:hover,button.on:hover{background:#ffffff;border-color:#ffffff;color:var(--bg)}
.logout-form{margin:0;display:inline-block}
a:focus-visible,button:focus-visible,input:focus-visible,video:focus-visible{outline:2px solid var(--fg);outline-offset:2px}
a:focus,button:focus,input:focus,video:focus{outline:2px solid var(--fg);outline-offset:2px}
a:focus:not(:focus-visible),button:focus:not(:focus-visible){outline:none}
#back{display:none;padding:5px 8px;font-family:var(--mono)}
main{max-width:720px;margin:0 auto;padding:14px 16px 48px}
.chips{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:12px}
.bar{display:flex;align-items:center;gap:6px;margin-bottom:10px;flex-wrap:wrap}
.bar .spacer{flex:1}
.date-label{
  font:500 13px/1.2 var(--mono);font-variant-numeric:tabular-nums;
  color:var(--fg);min-width:96px;text-align:center;
}
.list{
  border:1px solid var(--border);border-radius:8px;overflow:hidden;
  background:var(--surface);
}
.row{
  display:flex;flex-direction:column;gap:3px;
  width:100%;text-align:left;
  background:transparent;border:0;border-bottom:1px solid #1b1b1b;border-radius:0;
  padding:10px 12px;margin:0;color:var(--fg);
  font:14px/1.35 var(--sans);
  transition:background-color 120ms var(--ease);
}
.row:last-child{border-bottom:0}
.row:hover{background:var(--hover)}
.row.active{background:#1b1b1b;box-shadow:inset 2px 0 0 var(--fg)}
.row .main-col{display:flex;align-items:baseline;gap:8px;min-width:0;width:100%}
.row .idx{
  font:12px/1 var(--mono);font-variant-numeric:tabular-nums;
  color:var(--dim);min-width:16px;text-align:right;flex-shrink:0;
}
.row .t{font-weight:500;color:var(--fg);min-width:0;flex:1}
.row .s{
  font:12px/1.35 var(--mono);font-variant-numeric:tabular-nums;
  color:var(--muted);padding-left:24px;min-width:0;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}
.live{
  display:inline-flex;align-items:center;gap:4px;
  color:var(--bad);font:600 11px/1 var(--mono);letter-spacing:0.04em;
  margin-right:6px;vertical-align:1px;
}
.live::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--bad);display:inline-block}
.sec{
  font:600 11px/1 var(--mono);color:var(--muted);
  text-transform:uppercase;letter-spacing:0.08em;
  margin:16px 0 6px;
}
.Smooth,.OK{color:var(--ok)}.lag{color:var(--warn)}.fail{color:var(--bad)}
input{
  width:100%;font:14px/1.4 var(--sans);color:var(--fg);
  background:var(--surface);border:1px solid var(--border);border-radius:6px;
  padding:9px 11px;margin-bottom:10px;
  transition:border-color 120ms var(--ease);
}
input::placeholder{color:var(--dim)}
input:focus{border-color:var(--border-strong)}
#player-wrap{display:none;margin-bottom:12px}
video{
  width:100%;background:#000;border:1px solid var(--border);border-radius:8px;
  aspect-ratio:16/9;display:block;margin-bottom:8px;
}
#status{
  font:12px/1.4 var(--mono);color:var(--muted);
  margin:0 0 10px;min-height:1.4em;
}
.muted{color:var(--muted);font:13px/1.5 var(--mono);margin:8px 0}
.empty{padding:18px 12px;color:var(--muted);font:13px/1.5 var(--mono)}
.foot-btn{margin-top:10px}
a>button{pointer-events:none}
.row,.tab,.chip,button,input,video{scroll-margin:64px}
@media (max-width:540px){
  .row{padding:11px 12px}
  .row .s{white-space:normal}
  .chip{padding:7px 9px}
  button{padding:7px 10px}
}
@media (prefers-reduced-motion:reduce){
  *{transition:none !important;scroll-behavior:auto !important}
}
</style></head><body>
<header><div class="hdr"><button id="back" onclick="history.back()" aria-label="Back">&larr;</button><h1 id="title">sports-cli</h1>
<nav class="nav"><a class="tab" id="tab-sports" href="#/">Sports</a><a class="tab" id="tab-tv" href="#/tv">TV</a><a class="tab" id="tab-replays" href="#/replays">Replays</a><a class="tab" id="tab-search" href="#/search">Search</a></nav><!--LOGOUT--></div></header>
<main><div id="player-wrap"><video id="video" controls playsinline autoplay tabindex="0"></video><div class="bar"><button id="jump-live" onclick="jumpLive()">Jump to live</button></div></div><div id="status" role="status">If this message stays here, this browser could not start Sports CLI. Try reloading or using another browser.</div><div id="view"></div></main>
<script>
const view = document.getElementById('view'), statusLine = document.getElementById('status'), video = document.getElementById('video'), playerWrap = document.getElementById('player-wrap'), jumpLiveBtn = document.getElementById('jump-live');
let hls = null, timer = null, channels = null, replayLeagues = null, leaguesCache = null, showFailed = false, sideFilter = 'all', route = 0;
let currentRows = [], currentQuery = '', currentIsLive = true, checkInFlight = false, checkProgress = '', triedSources = new Set();
let autoFailovers = 0, stallTimer = null;
const SHORT_LEAGUE = {
  nba: 'NBA', wnba: 'WNBA', ncaam: 'NCAAM', ncaaw: 'NCAAW',
  nfl: 'NFL', ncaaf: 'NCAAF', mlb: 'MLB', nhl: 'NHL',
  mls: 'MLS', epl: 'EPL', laliga: 'La Liga', bundesliga: 'Bundesliga',
  seriea: 'Serie A', ligue1: 'Ligue 1', ligamx: 'Liga MX', ucl: 'UCL'
};
// Some embedded browsers disable storage for a site. Preferences are optional.
function readPreference(key) {
  try { return window.localStorage.getItem(key); } catch (e) { return null; }
}
function writePreference(key, value) {
  try { window.localStorage.setItem(key, value); } catch (e) {}
}
let backupEnabled = readPreference('backup') !== '0';
let playback = null, activeSourceIdx = null;
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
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
function tBufferedAhead() {
  try {
    const cur = video.currentTime || 0;
    const b = video.buffered;
    if (!b || !b.length) return 0;
    for (let k = 0; k < b.length; k++) {
      if (b.start(k) <= cur + 0.5 && b.end(k) >= cur) {
        return Math.max(0, Math.round((b.end(k) - cur) * 100) / 100);
      }
    }
  } catch (e) {}
  return 0;
}
const tSessionId = tUuid();
const tBrowser = tBrowserBucket();
let tQueue = [], tFlushTimer = null, tLastNetKey = '';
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
function tEnsureFlushLoop() {
  if (!tFlushTimer && typeof setInterval === 'function' && (window.fetch || (navigator && navigator.sendBeacon))) {
    tFlushTimer = setInterval(() => tFlush(false), 15000);
  }
}
function tEmit(event, extra, immediate) {
  try {
    const net = tNetInfo();
    const item = Object.assign({event: event, net_type: net.net_type, downlink_mbps: net.downlink_mbps,
      rtt_ms: net.rtt_ms, save_data: net.save_data, online: net.online}, extra || {});
    if (tQueue.length >= 60) tQueue.shift();
    tQueue.push(item);
    if (immediate) tFlush(false);
    else tEnsureFlushLoop();
  } catch (e) {}
}
function tEmitNetChange() {
  try {
    const net = tNetInfo();
    const key = [net.online, net.net_type || '', net.downlink_mbps, net.rtt_ms].join('|');
    if (key === tLastNetKey) return;
    tLastNetKey = key;
    tEmit('network_change', {data: {}}, !net.online);
  } catch (e) {}
}
function tEmitSummary(session, useBeacon) {
  if (!session || session.summarySent) return;
  session.summarySent = true;
  const watchS = session.openedAt ? Math.max(0, Math.round((Date.now() - session.openedAt) / 100) / 10) : 0;
  const avgKbps = session.kbpsCount ? Math.round(session.kbpsSum / session.kbpsCount) : undefined;
  const minKbps = session.minKbps != null ? Math.round(session.minKbps) : undefined;
  tEmit('session_summary', {
    provider: session.provider, kind: session.kind, quality: session.quality,
    source_hash: session.sourceHash, label: session.gameLabel,
    data: {
      watch_s: watchS,
      stall_count: session.stallCount || 0,
      stall_ms: Math.round(session.stallTotalMs || 0),
      avg_kbps: avgKbps,
      min_kbps: minKbps,
      failover_count: session.failoverCount || 0,
      source_index: session.sourceIdx
    }
  }, !useBeacon);
  if (useBeacon) tFlush(true);
}
try {
  window.addEventListener('online', tEmitNetChange);
  window.addEventListener('offline', tEmitNetChange);
  const tConn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
  if (tConn && tConn.addEventListener) tConn.addEventListener('change', tEmitNetChange);
  window.addEventListener('pagehide', () => {
    if (playback) tEmitSummary(playback, true);
    else tFlush(true);
  });
} catch (e) {}
function leagueLabel(l) {
  return SHORT_LEAGUE[l.id] || l.name.replace(/^Soccer:\s*/, '');
}
async function api(path) {
  const r = await fetch(path); const data = await r.json().catch(() => ({error: 'Bad reply'}));
  if (!r.ok) throw new Error(data.error || r.status); return data;
}
let hlsLibrary;
function browserHls() {
  const safari = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Safari\//.test(navigator.userAgent) && !/Chrome|Chromium|Android/.test(navigator.userAgent));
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
function frame(title, back, tab) {
  document.getElementById('title').textContent = title;
  document.getElementById('back').style.display = back ? 'inline-flex' : 'none';
  for (const name of ['sports', 'tv', 'replays', 'search']) {
    const link = document.getElementById('tab-' + name);
    if (tab === name) { link.classList.add('on'); link.setAttribute('aria-current', 'page'); }
    else { link.classList.remove('on'); link.removeAttribute('aria-current'); }
  }
}
function cancelRetry(session) {
  if (!session) return;
  clearTimeout(session.retryTimer);
  session.retryTimer = null;
  session.probing = false;
}
function stopWatchdog() {
  if (stallTimer) { clearInterval(stallTimer); stallTimer = null; }
}
function stop() {
  stopWatchdog();
  cancelRetry(playback);
  if (playback && playback.openedAt) tEmitSummary(playback, false);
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
function requestPlayback(session) {
  const started = video.play();
  if (started && started.catch) started.catch(error => {
    if (playback === session && error.name === 'NotAllowedError') say('Press play to start.');
  });
}
function jumpLive() {
  if (hls && hls.liveSyncPosition) { video.currentTime = hls.liveSyncPosition; }
  else if (video.seekable && video.seekable.length) { video.currentTime = video.seekable.end(video.seekable.length - 1); }
}
function todayStr() {
  const d = new Date();
  return `${d.getFullYear()}-${('0' + (d.getMonth() + 1)).slice(-2)}-${('0' + d.getDate()).slice(-2)}`;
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
function formatTime(iso) {
  return new Date(iso).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
}

function nextFallbackSource(excludeIdx) {
  if (!currentRows.length) return null;
  const activeRow = currentRows.find(r => r.i === excludeIdx);
  const preferredSide = activeRow && activeRow.side && activeRow.side !== '-' ? activeRow.side : null;
  const candidates = currentRows.filter(r =>
    r.i !== excludeIdx && !r.failed && !triedSources.has(r.i) &&
    (sideFilter === 'all' || r.side === sideFilter)
  );
  if (!candidates.length) return null;
  if (preferredSide) {
    const sameSideOk = candidates.find(r => r.ok && r.side === preferredSide);
    if (sameSideOk) return sameSideOk;
    const sameSide = candidates.find(r => r.side === preferredSide);
    if (sameSide) return sameSide;
  }
  return candidates.find(r => r.ok) || candidates[0];
}

function failoverPlayback(session, reason) {
  if (playback !== session || session.userPaused) return false;
  if (currentIsLive && autoFailovers < 4) {
    const next = nextFallbackSource(activeSourceIdx);
    if (next) {
      autoFailovers++;
      session.failoverCount = (session.failoverCount || 0) + 1;
      const fromIdx = activeSourceIdx;
      const badRow = currentRows.find(r => r.i === activeSourceIdx);
      if (badRow) { badRow.failed = true; badRow.ok = false; badRow.status = 'Not working'; }
      tEmit('failover', {
        provider: session.provider, kind: session.kind, quality: session.quality,
        source_hash: session.sourceHash, label: session.gameLabel,
        data: {
          from_index: fromIdx, to_index: next.i,
          from_provider: session.provider, to_provider: next.name,
          from_kind: session.kind, reason: reason
        }
      }, true);
      say(`${reason} Switching to ${next.name}...`);
      play(currentQuery, next.i, null, currentIsLive, true);
      return true;
    }
  }
  return false;
}

function startWatchdog(session) {
  stopWatchdog();
  session.lastTime = video.currentTime || 0;
  session.lastProgressAt = Date.now();
  session.stallStage = 0;
  stallTimer = setInterval(() => {
    if (playback !== session || session.userPaused || video.ended || !session.url) return;
    const now = Date.now();
    const cur = video.currentTime || 0;
    if (cur > session.lastTime + 0.05) {
      session.lastTime = cur;
      session.lastProgressAt = now;
      if (session.stallStage > 0) {
        const dur = session.stallStartedAt ? Math.max(0, now - session.stallStartedAt) : 0;
        session.stallTotalMs = (session.stallTotalMs || 0) + dur;
        session.stallStartedAt = null;
        session.stallStage = 0;
        tEmit('stall', {
          provider: session.provider, kind: session.kind, quality: session.quality,
          source_hash: session.sourceHash, label: session.gameLabel,
          data: {ms: dur, buffered_ahead_s: tBufferedAhead(), current_time_s: Math.round(cur * 10) / 10, recovery_step: 'recovered'}
        }, false);
        say('Playing' + (session.note ? '. ' + session.note : '.'));
      }
      if (session.healthySince == null) session.healthySince = cur;
      if (cur - session.healthySince >= 12) {
        session.retries = 0;
        session.fragErrors = 0;
        autoFailovers = 0;
      }
      return;
    }
    const stalledMs = now - session.lastProgressAt;
    if (stalledMs < 4000) return;
    if (session.stallStage === 0) {
      session.stallStage = 1;
      session.stallStartedAt = now;
      session.stallCount = (session.stallCount || 0) + 1;
      tEmit('stall', {
        provider: session.provider, kind: session.kind, quality: session.quality,
        source_hash: session.sourceHash, label: session.gameLabel,
        data: {ms: stalledMs, buffered_ahead_s: tBufferedAhead(), current_time_s: Math.round(cur * 10) / 10, recovery_step: 'nudge'}
      }, false);
      say('Buffering... nudging stream.');
      try {
        if (hls) {
          if (hls.liveSyncPosition && cur > 0 && hls.liveSyncPosition - cur > 12) {
            video.currentTime = hls.liveSyncPosition;
          }
          hls.startLoad();
        } else if (video.readyState < 3) {
          requestPlayback(session);
        }
      } catch (e) {}
    } else if (stalledMs >= 8000 && session.stallStage === 1) {
      session.stallStage = 2;
      session.healthySince = null;
      tEmit('stall', {
        provider: session.provider, kind: session.kind, quality: session.quality,
        source_hash: session.sourceHash, label: session.gameLabel,
        data: {ms: stalledMs, buffered_ahead_s: tBufferedAhead(), current_time_s: Math.round(cur * 10) / 10, recovery_step: 'restart'}
      }, false);
      say('Stream froze. Reconnecting...');
      session.restarting = true;
      try {
        if (hls) { clearHls(); startHls(session); }
        else { video.load(); }
      } finally {
        session.restarting = false;
      }
      requestPlayback(session);
    } else if (stalledMs >= 13000) {
      const dur = session.stallStartedAt ? Math.max(0, now - session.stallStartedAt) : stalledMs;
      session.stallTotalMs = (session.stallTotalMs || 0) + dur;
      session.stallStartedAt = now;
      tEmit('stall', {
        provider: session.provider, kind: session.kind, quality: session.quality,
        source_hash: session.sourceHash, label: session.gameLabel,
        data: {ms: stalledMs, buffered_ahead_s: tBufferedAhead(), current_time_s: Math.round(cur * 10) / 10, recovery_step: 'failover'}
      }, true);
      if (!failoverPlayback(session, 'Stream stalled.')) {
        retryPlayback(session, true);
      }
    }
  }, 1500);
}

function retryPlayback(session, restart, fastFail) {
  if (playback !== session || session.userPaused) return;
  if (fastFail && failoverPlayback(session, 'Source blocked or failed.')) return;
  if (session.probing) {
    cancelRetry(session);
    restart = true;
  }
  if (session.retryTimer) return;
  if (session.retries >= 2 && failoverPlayback(session, 'Stream stopped.')) return;
  if (session.retries >= 5) {
    say('The stream stopped. Try another source.');
    return;
  }
  const delay = 400 * (2 ** session.retries++);
  session.healthySince = null;
  session.lastProgressAt = Date.now();
  say('Stream interrupted. Reconnecting...');
  session.retryTimer = setTimeout(() => {
    session.retryTimer = null;
    if (playback !== session || session.userPaused) return;
    if (hls && !restart) {
      const position = video.currentTime;
      session.probing = true;
      session.retryTimer = setTimeout(() => {
        session.retryTimer = null;
        session.probing = false;
        if (video.currentTime < position + 0.25) retryPlayback(session, true);
      }, 4500);
      hls.startLoad();
      return;
    }
    session.restarting = true;
    try {
      if (hls) { clearHls(); startHls(session); }
      else video.load();
    } finally {
      session.restarting = false;
    }
    requestPlayback(session);
  }, delay);
}

function startHls(session) {
  const Hls = session.Hls;
  const player = hls = new Hls({
    liveSyncDurationCount: 3,
    liveMaxLatencyDurationCount: 8,
    lowLatencyMode: false,
    maxBufferLength: 20,
    maxMaxBufferLength: 40,
    maxBufferHole: 0.5,
    manifestLoadingTimeOut: 10000,
    manifestLoadingMaxRetry: 2,
    levelLoadingTimeOut: 10000,
    levelLoadingMaxRetry: 2,
    fragLoadingTimeOut: 12000,
    fragLoadingMaxRetry: 2,
    fragLoadingRetryDelay: 500
  });
  session.fragErrors = 0;
  player.on(Hls.Events.FRAG_LOADED, (_, data) => {
    if (hls !== player) return;
    session.fragErrors = 0;
    try {
      const stats = data && data.frag && data.frag.stats;
      const bytes = stats ? (stats.total || stats.loaded || 0) : 0;
      const loadMs = stats && stats.loading ? (stats.loading.end - stats.loading.start) : 0;
      if (bytes > 0 && loadMs >= 20) {
        const kbps = (bytes * 8) / loadMs;
        session.kbpsSum = (session.kbpsSum || 0) + kbps;
        session.kbpsCount = (session.kbpsCount || 0) + 1;
        if (session.minKbps == null || kbps < session.minKbps) session.minKbps = kbps;
      }
    } catch (e) {}
  });
  player.on(Hls.Events.ERROR, (_, error) => {
    if (hls !== player) return;
    const code = error && error.response ? error.response.code : 0;
    const is403 = code === 403 || code === 401;
    tEmit('hls_error', {
      provider: session.provider, kind: session.kind, quality: session.quality,
      source_hash: session.sourceHash, label: session.gameLabel,
      data: {
        http_status: code || 0,
        error_type: error && error.type ? String(error.type) : 'unknown',
        error_details: error && error.details ? String(error.details) : 'unknown',
        fatal: !!error.fatal,
        source_index: session.sourceIdx
      }
    }, !!error.fatal || is403);
    if (!error.fatal) {
      if (is403) {
        session.fragErrors = (session.fragErrors || 0) + 1;
        if (session.fragErrors >= 2) retryPlayback(session, true, true);
      } else if (error.details === Hls.ErrorDetails.FRAG_LOAD_ERROR || error.details === Hls.ErrorDetails.FRAG_LOAD_TIMEOUT) {
        session.fragErrors = (session.fragErrors || 0) + 1;
        if (session.fragErrors >= 3) retryPlayback(session, false, false);
      }
      return;
    }
    const restart = error.type !== Hls.ErrorTypes.NETWORK_ERROR || is403 ||
      error.details === Hls.ErrorDetails.MANIFEST_LOAD_ERROR || error.details === Hls.ErrorDetails.MANIFEST_LOAD_TIMEOUT;
    retryPlayback(session, restart, is403);
  });
  player.loadSource(session.url);
  player.attachMedia(video);
}

function gameRow(g, idx, league, showLeague) {
  const meta = (showLeague ? esc(league.toUpperCase()) + ' · ' : '') + formatTime(g.start) + (g.tv ? ' · ' + esc(g.tv) : '');
  return `<a class="row" href="#/game/${league}/${g.id}"><span class="main-col"><span class="idx">${idx + 1}</span><span class="t">${g.state === 'live' ? '<span class="live">LIVE</span>' : ''}${esc(g.title)}</span></span><span class="s">${meta}</span></a>`;
}

async function sports(league, day) {
  league = league || readPreference('league') || 'nba';
  day = day || todayStr();
  writePreference('league', league);
  frame('sports-cli', false, 'sports'); stop();
  view.innerHTML = `<div class="chips"></div><div class="bar"><a class="chip" href="#/league/${league}/${shiftDay(day, -1)}">&lsaquo; Prev</a><span class="date-label">${esc(formatDay(day))}</span><a class="chip" href="#/league/${league}/${shiftDay(day, 1)}">Next &rsaquo;</a><span class="spacer"></span>${day !== todayStr() ? `<a class="chip" href="#/league/${league}">Today</a>` : ''}</div><div id="games" class="list"><div class="empty">Loading games...</div></div>`;
  const chips = view.querySelector('.chips'), list = document.getElementById('games'), mine = route;
  const drawLeagues = leagues => {
    if (mine !== route) return;
    chips.innerHTML = leagues.map(l => `<a class="chip${l.id === league ? ' on' : ''}" href="#/league/${l.id}/${day}">${esc(leagueLabel(l))}</a>`).join('');
  };
  if (leaguesCache) {
    drawLeagues(leaguesCache);
  } else {
    api('api/leagues').then(leagues => {
      leaguesCache = leagues;
      drawLeagues(leagues);
    }).catch(() => { if (mine === route) chips.textContent = 'Could not load leagues.'; });
  }
  try {
    const games = await api('api/games?league=' + encodeURIComponent(league) + '&day=' + encodeURIComponent(day)); if (mine !== route) return;
    list.innerHTML = games.length
      ? games.map((g, i) => gameRow(g, i, league, false)).join('')
      : '<div class="empty">No live or upcoming games for this date.</div>';
  } catch (e) { list.innerHTML = '<div class="empty">Could not load games: ' + esc(e.message) + '</div>'; }
}

async function tvList() {
  frame('sports-cli / tv', false, 'tv'); stop();
  view.innerHTML = '<input id="q" placeholder="Filter channels..." autocomplete="off"><div id="ch" class="list"><div class="empty">Loading channels...</div></div>';
  const mine = route;
  try { channels = channels || await api('api/channels'); } catch (e) { document.getElementById('ch').innerHTML = '<div class="empty">Could not load channels: ' + esc(e.message) + '</div>'; return; }
  if (mine !== route) return;
  const q = document.getElementById('q'), box = document.getElementById('ch');
  const draw = () => {
    const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
    const hits = channels.filter(c => words.every(w => c.name.toLowerCase().includes(w)));
    const shown = words.length ? hits.slice(0, 200) : hits.filter(c => c.featured).concat(hits.filter(c => !c.featured).slice(0, 60));
    const series = shown.filter(c => c.group === 'shows'), live = shown.filter(c => c.group !== 'shows');
    const row = (c, i) => `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><span class="main-col"><span class="idx">${i + 1}</span><span class="t">${esc(c.name)}</span></span><span class="s">${c.group === 'shows' ? (c.count === 1 ? 'episode' : c.count + ' episodes') : c.count + ' src'}</span></a>`;
    let html = '';
    if (series.length) html += '<div class="sec">TV Shows</div>' + series.map((c, i) => row(c, i)).join('');
    if (live.length) html += (series.length ? '<div class="sec">Live TV</div>' : '') + live.map((c, i) => row(c, series.length + i)).join('');
    box.innerHTML = shown.length
      ? html + (hits.length > shown.length ? `<div class="empty">Showing ${shown.length} of ${hits.length} channels. Type to filter.</div>` : '')
      : '<div class="empty">No matching channels.</div>';
  };
  q.oninput = draw; draw();
}

async function replaysView(league) {
  frame('sports-cli / replays', false, 'replays'); stop();
  view.innerHTML = '<div class="chips"></div><div id="rep" class="list"><div class="empty">Loading replays...</div></div>';
  const chips = view.querySelector('.chips'), box = document.getElementById('rep'), mine = route;
  try { replayLeagues = replayLeagues || await api('api/replay_leagues'); } catch (e) { box.innerHTML = '<div class="empty">Could not load replay leagues.</div>'; return; }
  if (mine !== route) return;
  league = league || (replayLeagues.length ? replayLeagues[0].id : 'nba');
  chips.innerHTML = replayLeagues.map(l => `<a class="chip${l.id === league ? ' on' : ''}" href="#/replays/${l.id}">${esc(leagueLabel(l))}</a>`).join('');
  try {
    const items = await api('api/replays?league=' + encodeURIComponent(league)); if (mine !== route) return;
    box.innerHTML = items.length
      ? items.map((r, i) => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><span class="main-col"><span class="idx">${i + 1}</span><span class="t">${esc(r.title)}</span></span><span class="s">${esc(r.day)} · ${r.count} src</span></a>`).join('')
      : '<div class="empty">No replays found for this league.</div>';
  } catch (e) { box.innerHTML = '<div class="empty">Could not load replays: ' + esc(e.message) + '</div>'; }
}

async function searchView(initial) {
  frame('sports-cli / search', false, 'search'); stop();
  view.innerHTML = `<input id="sq" placeholder="Search teams, games, channels, or replays..." autocomplete="off" value="${esc(initial || '')}"><div id="sr" class="muted">Type a team, matchup, or channel name.</div>`;
  const sq = document.getElementById('sq'), box = document.getElementById('sr'), mine = route;
  let debounce = null;
  const run = async () => {
    const q = sq.value.trim();
    if (!q) { box.className = 'muted'; box.textContent = 'Type a team, matchup, or channel name.'; return; }
    box.className = 'muted'; box.textContent = 'Searching...';
    try {
      const res = await api('api/search?q=' + encodeURIComponent(q)); if (mine !== route) return;
      let html = '';
      if (res.games && res.games.length) {
        html += '<div class="sec">Live &amp; Upcoming</div><div class="list">' + res.games.map((g, i) => gameRow(g, i, g.league, true)).join('') + '</div>';
      }
      if (res.channels && res.channels.length) {
        html += '<div class="sec">Channels</div><div class="list">' + res.channels.map((c, i) => `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><span class="main-col"><span class="idx">${i + 1}</span><span class="t">${esc(c.name)}</span></span><span class="s">${c.count} src</span></a>`).join('') + '</div>';
      }
      if (res.replays && res.replays.length) {
        html += '<div class="sec">Replays</div><div class="list">' + res.replays.map((r, i) => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><span class="main-col"><span class="idx">${i + 1}</span><span class="t">${esc(r.title)}</span></span><span class="s">${esc(r.day)} · ${r.count} src</span></a>`).join('') + '</div>';
      }
      box.className = '';
      box.innerHTML = html || '<p class="muted">No matches found.</p>';
    } catch (e) { if (mine === route) box.textContent = 'Search failed: ' + e.message; }
  };
  sq.oninput = () => { clearTimeout(debounce); debounce = setTimeout(run, 250); };
  sq.focus();
  if (initial) run();
}

async function sources(query, title, tab, isLive = true) {
  frame(title, true, tab); stop();
  sideFilter = 'all';
  currentQuery = query;
  currentIsLive = isLive;
  currentRows = [];
  checkInFlight = false;
  checkProgress = '';
  triedSources = new Set();
  autoFailovers = 0;
  view.innerHTML = '<div class="list"><div class="empty">Finding sources...</div></div>';
  const mine = route;

  const renderRows = rows => {
    if (mine !== route) return;
    currentRows = rows;
    const hidden = rows.filter(r => r.hidden).length;
    const sides = new Set(rows.map(r => r.side).filter(s => s && s !== '-'));
    let visible = rows.filter(r => showFailed || !r.hidden);
    if (sideFilter !== 'all') visible = visible.filter(r => r.side === sideFilter);
    const cls = s => s.startsWith('Smooth') || s.startsWith('OK') ? 'OK' : s.startsWith('May lag') ? 'lag' : /Failed|HTTP|Not working/.test(s) ? 'fail' : '';
    const controls = `<div class="bar"><button onclick="refresh(true)">Refresh</button>${sides.size > 1 ? `<button class="${sideFilter === 'all' ? 'on' : ''}" onclick="sideFilter='all';redrawSources()">All</button>${[...sides].map(s => `<button class="${sideFilter === s ? 'on' : ''}" onclick="sideFilter='${esc(s)}';redrawSources()">${esc(s)}</button>`).join('')}` : ''}${checkProgress ? `<span class="muted" style="margin:0 4px">${esc(checkProgress)}</span>` : ''}<span class="spacer"></span>${isLive ? `<button class="${backupEnabled ? 'on' : ''}" onclick="toggleBackup()">Backup ${backupEnabled ? 'on' : 'off'}</button>` : ''}</div>`;
    view.innerHTML = controls
      + '<div class="list">'
      + (visible.length ? visible.map((r, i) => `<button class="row ${activeSourceIdx === r.i ? 'active' : ''}" data-source-idx="${r.i}" onclick="play(${esc(JSON.stringify(query))}, ${r.i}, this, ${isLive}, false)"><span class="main-col"><span class="idx">${i + 1}</span><span class="t">${esc(r.name)}</span></span><span class="s"><span class="${cls(r.status)}">${esc(r.status)}</span> · ${esc(r.quality)}${r.side !== '-' ? ' · ' + esc(r.side) : ''}${r.detail ? ' · ' + esc(r.detail) : ''}</span></button>`).join('') : '<div class="empty">No sources found yet. Try again closer to start time.</div>')
      + '</div>'
      + (hidden ? `<button class="foot-btn" onclick="showFailed=!showFailed;redrawSources()">${showFailed ? 'Hide' : 'Show'} ${hidden} failed</button>` : '');
  };

  const runChecks = async pending => {
    if (!pending || !pending.length || checkInFlight) return;
    checkInFlight = true;
    const total = pending.length;
    let done = 0;
    const batches = [];
    for (let k = 0; k < pending.length; k += 4) batches.push(pending.slice(k, k + 4));
    checkProgress = `Checking 0/${total}...`;
    renderRows(currentRows);
    let cursor = 0;
    const worker = async () => {
      while (cursor < batches.length && mine === route) {
        const batch = batches[cursor++];
        try {
          const res = await api('api/check?' + query + '&indices=' + batch.join(','));
          if (mine !== route) return;
          done += batch.length;
          checkProgress = done < total ? `Checking ${done}/${total}...` : '';
          if (res && res.sources) renderRows(res.sources);
        } catch (e) {
          done += batch.length;
          checkProgress = done < total ? `Checking ${done}/${total}...` : '';
        }
      }
    };
    await Promise.all([worker(), worker()]);
    checkInFlight = false;
    checkProgress = '';
    if (mine === route) renderRows(currentRows);
  };

  const draw = async (forceRefresh = false) => {
    if (mine !== route) return;
    let data;
    try { data = await api('api/sources?' + query + (forceRefresh ? '&refresh=1' : '')); } catch (e) { view.innerHTML = '<div class="list"><div class="empty">Could not find sources: ' + esc(e.message) + '</div></div>'; return; }
    if (mine !== route) return;
    const rows = data.sources || [];
    renderRows(rows);
    if (data.pending && data.pending.length) {
      runChecks(data.pending);
    } else if (rows.some(r => /^Checking/i.test(r.status))) {
      timer = setTimeout(() => draw(false), 2000);
    }
  };
  window.redrawSources = () => renderRows(currentRows);
  window.refresh = (force = false) => { clearTimeout(timer); checkInFlight = false; checkProgress = ''; draw(force); };
  window.toggleBackup = () => { backupEnabled = !backupEnabled; writePreference('backup', backupEnabled ? '1' : '0'); redrawSources(); };
  draw(false);
}

async function play(query, i, button, isLive = true, isAuto = false) {
  stop();
  activeSourceIdx = i;
  if (!isAuto) { triedSources = new Set(); autoFailovers = 0; }
  triedSources.add(i);
  const rowEl = button || view.querySelector(`.row[data-source-idx="${i}"]`);
  const rowMeta = currentRows.find(r => r.i === i);
  const label = (rowEl && rowEl.querySelector('.t') && rowEl.querySelector('.t').textContent) || (rowMeta && rowMeta.name) || ('source ' + (i + 1));
  Array.prototype.forEach.call(view.querySelectorAll('.row'), el => el.classList.remove('active'));
  if (rowEl) rowEl.classList.add('active');
  say((isAuto ? 'Switching to ' : 'Opening ') + label + '...');
  const gameLabel = (document.getElementById('title') && document.getElementById('title').textContent) || '';
  const session = playback = {
    retries: 0, fragErrors: 0, stallStage: 0, userPaused: false, restarting: false,
    lastTime: 0, lastProgressAt: Date.now(), openedAt: Date.now(), sourceIdx: i,
    provider: label, kind: isLive ? 'live' : 'vod', quality: (rowMeta && rowMeta.quality) || '',
    sourceHash: '', gameLabel: gameLabel, stallCount: 0, stallTotalMs: 0,
    failoverCount: 0, kbpsSum: 0, kbpsCount: 0, minKbps: null, firstFrameSent: false, summarySent: false
  };
  try {
    const urlPath = 'api/play?' + query + '&i=' + i + (isLive && !backupEnabled ? '&backup=0' : '');
    const [data, Hls] = await Promise.all([api(urlPath), browserHls()]);
    if (playback !== session) return;
    session.url = data.url;
    session.note = data.note;
    if (data.meta) {
      if (data.meta.provider) session.provider = data.meta.provider;
      if (data.meta.kind) session.kind = data.meta.kind;
      if (data.meta.quality) session.quality = data.meta.quality;
      if (data.meta.source_hash) session.sourceHash = data.meta.source_hash;
    }
    tEmit('play_start', {
      provider: session.provider, kind: session.kind, quality: session.quality,
      source_hash: session.sourceHash, label: session.gameLabel,
      data: {source_index: i, is_live: !!isLive, backup: !!(isLive && backupEnabled)}
    }, false);
    const progressive = /\.(mp4|m4v|webm|mkv)([?#]|$)/i.test(data.url);
    if (data.subtitles) {
      let track = video.querySelector ? video.querySelector('track') : null;
      if (!track && video.appendChild) {
        track = document.createElement('track');
        track.kind = 'subtitles'; track.label = 'English'; track.srclang = 'en'; track.default = true;
        video.appendChild(track);
      }
      if (track) track.src = data.subtitles;
    } else if (video.querySelectorAll) {
      video.querySelectorAll('track').forEach(t => t.remove());
    }
    if (progressive) { video.src = data.url; }
    else if (Hls && Hls.isSupported()) { session.Hls = Hls; startHls(session); }
    else if (video.canPlayType('application/vnd.apple.mpegurl')) video.src = data.url;
    else { say('This browser cannot play HLS video.'); return; }
    jumpLiveBtn.style.display = (isLive && !progressive) ? 'inline-flex' : 'none';
    playerWrap.style.display = 'block';
    startWatchdog(session);
    requestPlayback(session);
    scrollTo({top: 0, behavior: 'smooth'});
  } catch (e) {
    if (playback !== session) return;
    tEmit('play_error', {
      provider: session.provider, kind: session.kind, quality: session.quality,
      source_hash: session.sourceHash, label: session.gameLabel,
      data: {reason: e && e.message ? e.message : 'play failed', error_type: 'api_play', source_index: i}
    }, true);
    if (rowMeta) { rowMeta.failed = true; rowMeta.ok = false; rowMeta.status = 'Not working'; }
    if (window.redrawSources) window.redrawSources();
    if (!failoverPlayback(session, label + ' failed.')) {
      say(e.message + ' Try another source.');
    }
  }
}
video.addEventListener('error', () => {
  if (!playback || !playback.url || hls || !video.error) return;
  tEmit('play_error', {
    provider: playback.provider, kind: playback.kind, quality: playback.quality,
    source_hash: playback.sourceHash, label: playback.gameLabel,
    data: {reason: 'media_err_' + video.error.code, error_type: 'video_element', source_index: playback.sourceIdx}
  }, true);
  if (video.error.code === MediaError.MEDIA_ERR_NETWORK) retryPlayback(playback, true, false);
  else if (!failoverPlayback(playback, 'Playback error.')) say('The player stopped. Try another source.');
});
video.addEventListener('pause', () => {
  if (!playback || !playback.started || playback.restarting || video.ended || video.error) return;
  playback.userPaused = true;
  cancelRetry(playback);
});
video.addEventListener('play', () => {
  if (playback) {
    playback.userPaused = false;
    playback.lastProgressAt = Date.now();
  }
});
video.addEventListener('playing', () => {
  if (!playback || !playback.url) return;
  playback.started = true;
  playback.userPaused = false;
  playback.lastProgressAt = Date.now();
  playback.stallStage = 0;
  if (!playback.firstFrameSent) {
    playback.firstFrameSent = true;
    const ttff = playback.openedAt ? Math.max(0, Date.now() - playback.openedAt) : 0;
    let bwKbps, brKbps;
    try {
      if (hls && typeof hls.bandwidthEstimate === 'number' && isFinite(hls.bandwidthEstimate)) {
        bwKbps = Math.round(hls.bandwidthEstimate / 1000);
      }
      if (hls && hls.levels && hls.currentLevel >= 0 && hls.levels[hls.currentLevel]) {
        const br = hls.levels[hls.currentLevel].bitrate;
        if (typeof br === 'number' && isFinite(br)) brKbps = Math.round(br / 1000);
      }
    } catch (e) {}
    tEmit('first_frame', {
      provider: playback.provider, kind: playback.kind, quality: playback.quality,
      source_hash: playback.sourceHash, label: playback.gameLabel,
      data: {ttff_ms: ttff, bandwidth_kbps: bwKbps, bitrate_kbps: brKbps, source_index: playback.sourceIdx}
    }, false);
  }
  say('Playing' + (playback.note ? '. ' + playback.note : '.'));
});
video.addEventListener('timeupdate', () => {
  if (!playback || video.paused) return;
  if (video.currentTime > (playback.lastTime || 0) + 0.05) {
    playback.lastTime = video.currentTime;
    playback.lastProgressAt = Date.now();
  }
  if (!playback.retries) return;
  if (playback.healthySince == null) playback.healthySince = video.currentTime;
  if (video.currentTime - playback.healthySince >= 12) {
    playback.retries = 0;
    playback.fragErrors = 0;
  }
});

function go() {
  route++; clearTimeout(timer); say('');
  const parts = location.hash.replace(/^#\/?/, '').split('/');
  if (parts[0] === 'tv') return tvList();
  if (parts[0] === 'replays') return replaysView(parts[1]);
  if (parts[0] === 'search') return searchView(parts[1] ? decodeURIComponent(parts[1]) : '');
  if (parts[0] === 'league') return sports(parts[1], parts[2]);
  if (parts[0] === 'game') return sources(`league=${parts[1]}&game=${parts[2]}`, 'Sources', 'sports', true);
  if (parts[0] === 'channel') return sources('channel=' + parts[1], decodeURIComponent(parts[1]), 'tv', true);
  if (parts[0] === 'replay') return sources('replay=' + parts[1], decodeURIComponent(parts[2] || 'Replay'), 'replays', false);
  return sports();
}
function skipNestedButtons() {
  if (!view.querySelectorAll) return;
  for (const button of view.querySelectorAll('a > button')) button.tabIndex = -1;
}
if (typeof MutationObserver === 'function') {
  new MutationObserver(skipNestedButtons).observe(view, {childList: true, subtree: true});
}
function focusables() {
  return [...document.querySelectorAll('header a, header button, main a, main button, main input, video')]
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
    if (button && button.style.display !== 'none') { event.preventDefault(); history.back(); }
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
