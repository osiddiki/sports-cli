"""Phone-friendly web page served from this computer: browse games and TV channels, play in the browser.

Every request path starts with a secret token, so only people given the link can use it. Streams play
through /p/, which fetches each playlist and segment with the headers the source needs (a browser
cannot send Referer itself) and rewrites playlist links to come back through the same proxy.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import gzip
import html
import ipaddress
import http.cookies
import hashlib
import http.server
import itertools
import json
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
from collections import OrderedDict
from http import HTTPStatus
from typing import NamedTuple

from . import app, providers, relay, remote, replays, shows, smart_search, tv, webauth

PORT = 8765
MIN_VISIBLE = app.MIN_VISIBLE_SOURCES
CHANNEL_TTL = 600
PROXY_LIMIT = 8000
URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')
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
    Api('api/sources', SESSION, lambda web, query: {'sources': web.listing(query).rows()}),
    Api('api/play', SESSION, lambda web, query: web.play(query)),
    Api('api/app/view', SESSION, lambda web, query: web.screen().view()),
    Api('api/app/key', SESSION, lambda web, query: web.screen().key(query['k'], query.get('text'))),
    Api('api/app/exit', SESSION, lambda web, query: web.screen().exited(int(query.get('code', 0)))),
)
_API_HANDLERS = {api.name: api.handler for api in _API}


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
        Route('GET', f'/{token}/media/', SESSION, 'prefix'),
    ]
    routes.extend(Route('GET', f'/{token}/{api.name}', api.access, 'exact') for api in _API)
    return routes


def route_access(method, path, token):
    for route_method, route_path, access, kind in password_routes(token):
        if method != route_method:
            continue
        if kind == 'exact' and path == route_path:
            return access
        if kind == 'prefix' and path.startswith(route_path):
            return access
    return None


class Listing:
    """The sources for one game or channel and their background check results."""
    def __init__(self, feeds, live=True):
        self.feeds, self.live = feeds, live
        self.checks = {}  # index -> ('checking' | 'OK' | 'n/a' | 'Failed' | 'HTTP n', height, speed)
        self.revision = secrets.token_hex(8)

    def failed(self, index):
        return app.failed_source_check(self.checks.get(index, (None,))[0])

    def rows(self):
        checks = self.checks.copy()
        default = (None, None, None)
        failed = [i for i in range(len(self.feeds)) if app.failed_source_check(checks.get(i, default)[0])]
        minimum_failed = max(0, MIN_VISIBLE - (len(self.feeds) - len(failed)))
        hidden = set(failed[minimum_failed:])
        order = sorted(range(len(self.feeds)), key=lambda i: app.source_rank(self.feeds[i], *checks.get(i, default)))
        rows = []
        for index in order:
            feed = self.feeds[index]
            status, height, speed = checks.get(index, default)
            display = app.describe_feed(feed, {'height': height, 'speed': speed}, status)
            rows.append({'i': index, 'name': display.name, 'side': display.side, 'quality': display.quality,
                         'status': display.check, 'detail': display.detail, 'failed': app.failed_source_check(status),
                         'hidden': index in hidden, 'ok': status == 'OK', 'checking': status == 'checking'})
        return rows

    def payload(self):
        return {'sources': self.rows(), 'revision': self.revision}


class Web:
    def __init__(self, config, token):
        self.token, self.config = token, config
        self.player = app.App(None, config)
        self.lock = threading.Lock()
        self.listings, self.proxied = {}, OrderedDict()
        self.games, self.channels = {}, (0, [])
        self.replay_games = OrderedDict()
        self.team_index = None
        self.checks = concurrent.futures.ThreadPoolExecutor(6)
        self.remote = None

    def screen(self):
        """The terminal app's screens for the OpenTUI front end, started on its first request."""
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
        with self.lock: self.games.update({(league, game.id): game for game in games})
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
        with self.lock:
            for game in grouped:
                rid = hashlib.sha256(json.dumps(game.identity).encode()).hexdigest()[:16]
                self.replay_games[rid] = game
                self.replay_games.move_to_end(rid)
                while len(self.replay_games) > 250:
                    self.replay_games.popitem(last=False)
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
                with self.lock:
                    self.games.update({(lg, g.id): g for g in games})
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
        with self.lock: previous = self.listings.get(name)
        if previous and query.get('refresh') != '1': return previous
        live = True
        if name.startswith('c:'):
            channel = next((item for item in self.directory() if item.name == query['channel']), None)
            if channel is None: raise KeyError('channel not found; reload the channel list')
            feeds = []
            for source in channel.sources:
                metadata = {'referer': source.referer} if source.referer else {}
                if source.kind == 'file':
                    metadata['file'] = shows.relative(source.url)
                    metadata['subtitle'] = shows.relative(source.subs) if source.subs else ''
                feeds.append(app.Feed(source.provider, source.label, url=source.url, kind=source.kind,
                                      headers=dict(source.headers), metadata=metadata))
        elif name.startswith('r:'):
            live = False
            with self.lock: game = self.replay_games.get(query['replay'])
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
            with self.lock: game = self.games.get((query['league'], query['game']))
            if game is None:
                self.game_list(query['league'], query.get('day'))
                with self.lock: game = self.games.get((query['league'], query['game']))
            if game is None: raise KeyError('unknown game; reload the schedule')
            feeds, _ = app.fetch_feeds(game, dict(self.config))
            feeds = [feed for feed in feeds if feed.kind != 'web']
        found = Listing(feeds, live=live)
        if live:
            kinds = self.player.sampleable_kinds()
            candidates = (i for i, feed in enumerate(feeds) if feed.kind in kinds)
            for i in itertools.islice(candidates, app.AUTO_CHECKS_PER_SCREEN):
                found.checks[i] = ('checking', None, None)
        with self.lock:
            current = self.listings.get(name)
            if current is not None and current is not previous: return current
            self.listings[name] = found
            if len(self.listings) > 40: self.listings.pop(next(iter(self.listings)))
        for index in list(found.checks):
            self.checks.submit(self.check, name, found, index)
        return found

    def check(self, name, found, index):
        with self.lock:
            if self.listings.get(name) is not found or found.failed(index): return
        try:
            result = self.player.auto_probe(found.feeds[index])
            checked = ('OK', result.get('height'), result.get('speed')) if result else ('n/a', None, None)
        except urllib.error.HTTPError as exc:
            checked = (f'HTTP {exc.code}', None, None)
        except Exception:  # noqa: BLE001 - providers fail in many ways
            checked = ('Failed', None, None)
        with self.lock:
            if not found.failed(index): found.checks[index] = checked

    # Playback

    def play(self, query):
        found = self.listing(query)
        if query.get('revision', found.revision) != found.revision:
            raise ValueError('The source list changed. Refresh it and choose a source again.')
        index = int(query['i'])
        feed = found.feeds[index]
        if feed.kind == 'file':
            return self.local_session(feed)

        backups = self.backups(found, index, limit=4) if (found.live and query.get('backup') != '0') else []
        pool = concurrent.futures.ThreadPoolExecutor(len(backups)) if backups else None
        pending = [(pool.submit(self.player.resolve_feed, found.feeds[i]), found.feeds[i]) for i in backups] if pool else []
        note = ''
        try:
            recovery = self.player.fallback_from_pending(pending, budget=6) if query.get('recover') == '1' else None
            try:
                url, headers = recovery.resolved if recovery else self.player.resolve_feed(feed)
            except app.DependencyError:
                raise
            except Exception as exc:
                found.checks[index] = ('Failed', None, None)
                fallback = self.player.fallback_from_pending(pending)
                if fallback is None:
                    raise RuntimeError(f'Source unavailable: {exc}') from exc
                url, headers = fallback.resolved
                note = f'Fallback: {fallback.feed.source} after {feed.source} failed.'
            else:
                if recovery:
                    note = f'Reconnected with {recovery.feed.source}.'
                elif pending:
                    primary_height = found.checks.get(index, (None, None, None))[1] or app.listed_height(feed)
                    backup_heights = {id(found.feeds[i]): found.checks.get(i, (None, None, None))[1] for i in backups}
                    url, headers = self.player.merge_backup(
                        url, headers, pending, primary_height=primary_height, backup_heights=backup_heights)
                    note = self.player.stream_notes.pop(url, '').strip()
        finally:
            if pool: pool.shutdown(wait=False, cancel_futures=True)
        # The terminal front end starts mpv itself; give it the same cache, retry and stall options as the app.
        options = app.mpv_command('', cache=self.player.cache)[1:-2]
        return {'url': self.register(url, headers, '.m3u8', allow_local=True), 'note': note, 'mpv': options}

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

    def backups(self, found, index, limit=2):
        """Up to `limit` other working sources for the same broadcast side, never mixing home and away."""
        feed = found.feeds[index]
        options = [i for i, item in enumerate(found.feeds) if i != index and not found.failed(i) and item.url != feed.url
                   and (feed.side == 'unknown' or item.side in (feed.side, 'unknown'))]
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

    def register(self, url, headers, suffix, *, allow_local=False):
        if not self._local_target(url, allow_local=allow_local):
            if not providers.public_url(url, any_port=True, require_dns=True):
                raise ValueError('non-public proxy target rejected')
        key = hashlib.sha256(json.dumps([url, headers], sort_keys=True).encode()).hexdigest()[:32]
        with self.lock:
            self.proxied[key] = (url, dict(headers))
            self.proxied.move_to_end(key)
            while len(self.proxied) > PROXY_LIMIT:
                self.proxied.popitem(last=False)
        return f'/{self.token}/p/{key}{suffix}'

    def proxy(self, key):
        with self.lock:
            target = self.proxied.get(key)
            if not target: raise KeyError('stream expired; choose the source again')
            self.proxied.move_to_end(key)
        url, headers = target
        local = self._local_relay(url)
        if local is not None:
            data, kind = local.get(url[len(local.base):])
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True), 'application/vnd.apple.mpegurl'
            return data, kind
        if self._ppv_resolver(url):
            data = self._fetch_ppv(url, headers)
            if data.lstrip()[:7] == b'#EXTM3U':
                return self.rewrite(data.decode('utf8', 'replace'), url, headers, allow_local=True), 'application/vnd.apple.mpegurl'
            try: return relay.unwrap_segment(data), 'video/mp2t'
            except ValueError: return data, 'application/octet-stream'
        data = relay._download(url, headers=headers, timeout=20)
        if data.lstrip()[:7] == b'#EXTM3U':
            return self.rewrite(data.decode('utf8', 'replace'), url, headers), 'application/vnd.apple.mpegurl'
        try: return relay.unwrap_segment(data), 'video/mp2t'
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
button{background:#2a6df4;border:0}.err{color:#ff8080;margin:0}</style></head><body>
<form method="post" action="/login"><h1>Sports</h1>__NOTE__
<input type="password" name="password" placeholder="Password" autocomplete="current-password" autofocus required maxlength="256">
<input type="hidden" name="csrf" value="__CSRF__"><button>Sign in</button></form></body></html>"""

LOGOUT = """<form method="post" action="/logout" class="logout-form">
<input type="hidden" name="csrf" value="__CSRF__"><button class="tab">Sign out</button></form>"""


def start(config, host='0.0.0.0', port=PORT):
    """The phone page's server, bound but not yet serving, with its Web and its links. Raises OSError."""
    token = config.get('web_token')
    if not token:
        token = config['web_token'] = secrets.token_urlsafe(12)
        app.save_config(config)
    web = Web(config, token)
    auth = webauth.Auth(app.CONFIG.parent)
    loopback_only = webauth.is_loopback(host)
    if auth.enabled and not loopback_only:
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
            if auth.enabled and not self.secure_transport():
                self.close_connection = True
                return self.reply(400, b'Open this page through its https link.', 'text/plain')
            if bad_target:
                self.close_connection = True
                if method == 'POST': return self.reply(404, b'Not found', 'text/plain')
                return self.reply(400, b'Bad request', 'text/plain')
            if not auth.enabled and method == 'POST':
                self.close_connection = True
                return self.reply(404, b'Not found', 'text/plain')
            access = route_access(method, path, token)
            if not auth.enabled and path in ('/', '/login', '/logout'):
                access = None
            if auth.enabled and method == 'POST':
                if access is None or not self.same_origin():
                    self.close_connection = True
                    denied = access is not None
                    return self.reply(403 if denied else 404, b'Forbidden' if denied else b'Not found', 'text/plain')
            if auth.enabled and access == SESSION and not self.authenticate():
                if method == 'GET': return self.redirect('/login')
                self.close_connection = True
                return self.reply(403, b'Forbidden', 'text/plain')
            if access is None:
                if auth.enabled and method == 'GET' and not self.authenticate():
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
            self.send_header('Cache-Control', 'private, max-age=600')
            self.send_header('Content-Length', str(max(0, end - start + 1) if size else 0))
            if partial: self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            for cookie in self.extra: self.send_header('Set-Cookie', cookie)
            self.end_headers()
            remaining = end - start + 1 if size else 0
            with open(target, 'rb') as source:
                source.seek(start)
                while remaining > 0:
                    chunk = source.read(min(262144, remaining))
                    if not chunk: break
                    self.wfile.write(chunk); remaining -= len(chunk)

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
            if auth.enabled: self.send_header('X-Frame-Options', 'DENY')
            for header in self.extra:
                name, _, value = header.partition(': ') if header.startswith('Retry-After') else ('Set-Cookie', '', header)
                self.send_header(name, value)
            if self.close_connection: self.send_header('Connection', 'close')
            self.end_headers(); self.wfile.write(body)

        def serve(self, method, parts):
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
                    page = PAGE
                    logout = LOGOUT.replace('__CSRF__', auth.csrf_for(self.session)) if auth.enabled else ''
                    page = page.replace('<!--LOGOUT-->', logout)
                    return self.reply(200, page.encode(), 'text/html; charset=utf-8', compress=True)
                if path == 'manifest.json': return self.reply(200, MANIFEST.encode(), 'application/manifest+json')
                if path.startswith('media/'):
                    return self.serve_media(urllib.parse.unquote(path[len('media/'):]))
                if path.startswith('p/'):
                    body, kind = web.proxy(path[2:].split('.')[0])
                    return self.reply(200, body, kind)
                handler = _API_HANDLERS.get(path)
                if handler is None: return self.reply(404, b'Not found', 'text/plain')
                self.reply(200, json.dumps(handler(web, query)).encode(), 'application/json', compress=path in COMPRESSIBLE_ROUTES)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                try: self.reply(502, json.dumps({'error': str(exc) or type(exc).__name__}).encode(), 'application/json')
                except (BrokenPipeError, ConnectionResetError): pass

    try: server = relay._Server((host, port), Handler)
    except OSError:
        web.close(); raise
    if auth.enabled and not webauth.is_loopback(server.server_address[0]):
        server.server_close(); web.close()
        raise OSError('a password is set, but the page would listen beyond this computer: use --web-host 127.0.0.1')
    server.daemon_threads = True
    port = server.server_address[1]
    return server, web, [f'http://{address}:{port}/{token}/' for address in addresses()]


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
:root{--bg:#0b0d10;--panel:#15191e;--line:#262c33;--text:#e8ecf0;--muted:#8b949e;--accent:#4aa3ff;--good:#3fb950;--warn:#d29922;--bad:#f85149}
*{box-sizing:border-box}
a{color:inherit;text-decoration:none}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom)}
header{position:sticky;top:0;z-index:2;background:rgba(11,13,16,.94);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.hdr{max-width:820px;margin:0 auto;padding:10px 16px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
header h1{font-size:17px;margin:0;flex:1;min-width:90px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
button,.tab{font:inherit;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:7px 11px;cursor:pointer;font-size:14px}
button:hover,.tab:hover{border-color:#3a434d}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.logout-form{margin:0;display:inline-flex}
#back{display:none}
main{max-width:820px;margin:0 auto;padding:12px 16px 40px}
.chips{display:flex;gap:8px;overflow-x:auto;padding-bottom:8px;margin-bottom:8px;scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chips button{white-space:nowrap}
.bar{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
.bar .spacer{flex:1}
.date-label{font-weight:600;font-size:15px;min-width:110px;text-align:center}
.row{display:block;width:100%;text-align:left;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:0 0 8px;color:var(--text)}
.row.active{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.row .t{font-weight:600}
.row .s{color:var(--muted);font-size:14px;margin-top:2px}
.live{color:var(--bad);font-weight:700;font-size:12px;margin-right:6px;letter-spacing:.03em}
.sec{font-size:13px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin:16px 0 8px}
.Smooth,.OK{color:var(--good)}.lag{color:var(--warn)}.fail{color:var(--bad)}
input{width:100%;font:inherit;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:10px}
#player-wrap{display:none;margin-bottom:10px}
video{width:100%;background:#000;border-radius:12px;aspect-ratio:16/9;display:block;margin-bottom:8px}
#status{color:var(--muted);font-size:14px;margin:6px 0 10px;min-height:1em}
.muted{color:var(--muted)}
</style></head><body>
<header><div class="hdr"><button id="back" onclick="history.back()">&larr;</button><h1 id="title">Sports</h1>
<a class="tab" id="tab-sports" href="#/">Sports</a><a class="tab" id="tab-tv" href="#/tv">TV</a><a class="tab" id="tab-replays" href="#/replays">Replays</a><a class="tab" id="tab-search" href="#/search">Search</a><!--LOGOUT--></div></header>
<main><div id="player-wrap"><video id="video" controls playsinline autoplay></video><div class="bar"><button id="jump-live" onclick="jumpLive()">Jump to live</button></div></div><div id="status" role="status"></div><div id="view"></div></main>
<script>
const view = document.getElementById('view'), statusLine = document.getElementById('status'), video = document.getElementById('video'), playerWrap = document.getElementById('player-wrap'), jumpLiveBtn = document.getElementById('jump-live');
let hls = null, timer = null, channels = null, replayLeagues = null, showFailed = false, sideFilter = 'all', route = 0;
let backupEnabled = localStorage.getItem('backup') !== '0';
let playback = null, activeSourceIdx = null;
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function api(path) {
  const r = await fetch(path, {signal: globalThis.AbortSignal?.timeout?.(50000)});
  if (r.redirected && new URL(r.url).pathname === '/login') {
    throw new Error('Your session expired. Reload the page and sign in again.');
  }
  const data = await r.json().catch(() => {
    throw new Error(r.ok ? 'The server returned an unreadable response.' : `The server returned HTTP ${r.status}.`);
  });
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
    script.onerror = () => { script.remove(); hlsLibrary = null; resolve(null); };
    document.head.append(script);
  });
  return hlsLibrary;
}
function frame(title, back, tab) {
  document.getElementById('title').textContent = title;
  document.getElementById('back').style.display = back ? 'block' : 'none';
  for (const name of ['sports', 'tv', 'replays', 'search']) {
    document.getElementById('tab-' + name).classList.toggle('on', tab === name);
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
function stop() {
  cancelRetry(playback);
  playback = null;
  activeSourceIdx = null;
  clearHls();
  video.pause(); video.removeAttribute('src'); video.load(); playerWrap.style.display = 'none';
}
function clearHls() {
  const previous = hls;
  hls = null;
  previous?.destroy();
}
function say(text) { statusLine.textContent = text || ''; }
function requestPlayback(session) {
  video.play().catch(error => {
    if (playback === session && error.name === 'NotAllowedError') {
      session.userPaused = true;
      cancelRetry(session);
      say('Tap play to continue.');
    }
  });
}
function watchPlayback(session) {
  if (playback !== session || !session?.url || session.userPaused || session.retryTimer ||
      session.resolving || document.hidden || video.ended) return;
  clearTimeout(session.stallTimer);
  session.stallTimer = setTimeout(() => {
    session.stallTimer = null;
    if (!document.hidden) retryPlayback(session, true, true);
  }, 12000);
}
function jumpLive() {
  if (hls && hls.liveSyncPosition) { video.currentTime = hls.liveSyncPosition; }
  else if (video.seekable?.length) { video.currentTime = video.seekable.end(video.seekable.length - 1); }
}
function todayStr() {
  const date = new Intl.DateTimeFormat('en', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts();
  const parts = Object.fromEntries(date.map(({type, value}) => [type, value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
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
    if (session.isLive && (renew || session.retries > 1)) {
      session.resolving = true;
      const alternate = session.retries % 2 === 0 ? '&recover=1' : '';
      let data;
      try {
        data = await api(session.path + alternate);
      } catch {
      } finally {
        session.resolving = false;
      }
      if (playback !== session || session.userPaused) return;
      if (!data) { retryPlayback(session, true, true); return; }
      session.url = data.url;
      session.note = data.note;
    }
    if (!session.isLive && session.started && video.currentTime > 0) session.resumeAt = video.currentTime;
    session.restarting = true;
    try {
      if (hls) { clearHls(); startHls(session); }
      else if (video.getAttribute('src') === session.url) video.load();
      else video.src = session.url;
    } finally {
      session.restarting = false;
    }
    requestPlayback(session);
    watchPlayback(session);
  }, delay);
}

function startHls(session) {
  const Hls = session.Hls;
  const player = hls = new Hls({liveSyncDurationCount: 3});
  player.on(Hls.Events.ERROR, (_, error) => {
    if (hls !== player || !error.fatal) return;
    const restart = error.type !== Hls.ErrorTypes.NETWORK_ERROR ||
      error.details === Hls.ErrorDetails.MANIFEST_LOAD_ERROR || error.details === Hls.ErrorDetails.MANIFEST_LOAD_TIMEOUT;
    retryPlayback(session, restart);
  });
  player.loadSource(session.url);
  player.attachMedia(video);
}

async function sports(league, day) {
  league = league || localStorage.getItem('league') || 'nba';
  day = day || todayStr();
  try { localStorage.setItem('league', league); } catch (e) {}
  frame('Sports', false, 'sports'); stop();
  view.innerHTML = `<div class="chips"></div><div class="bar"><a href="#/league/${league}/${shiftDay(day, -1)}"><button>&lsaquo; Prev</button></a><span class="date-label">${esc(formatDay(day))}</span><a href="#/league/${league}/${shiftDay(day, 1)}"><button>Next &rsaquo;</button></a><span class="spacer"></span>${day !== todayStr() ? `<a href="#/league/${league}"><button>Today</button></a>` : ''}</div><div id="games" class="muted">Loading games...</div>`;
  const chips = view.querySelector('.chips'), list = document.getElementById('games'), mine = route;
  api('api/leagues').then(leagues => {
    if (mine !== route) return;
    chips.innerHTML = leagues.map(l => `<a href="#/league/${l.id}/${day}"><button class="${l.id === league ? 'tab on' : ''}">${esc(l.name)}</button></a>`).join('');
    chips.querySelector('.on')?.scrollIntoView({inline: 'center', block: 'nearest'});
  }).catch(() => { if (mine === route) chips.textContent = 'Could not load leagues.'; });
  try {
    const games = await api('api/games?league=' + encodeURIComponent(league) + '&day=' + encodeURIComponent(day)); if (mine !== route) return;
    list.className = '';
    list.innerHTML = games.length ? games.map(g => `<a class="row" href="#/game/${league}/${g.id}/${day}"><div class="t">${g.state === 'live' ? '<span class="live">LIVE</span>' : ''}${esc(g.title)}</div><div class="s">${new Date(g.start).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'})}${g.tv ? ' · ' + esc(g.tv) : ''}</div></a>`).join('')
      : '<p class="muted">No live or upcoming games for this date.</p>';
  } catch (e) { list.textContent = 'Could not load games: ' + e.message; }
}

async function tvList() {
  frame('Live TV', false, 'tv'); stop();
  view.innerHTML = '<input id="q" placeholder="Search channels" autocomplete="off"><div id="ch" class="muted">Loading channels...</div>';
  const mine = route;
  try { channels = channels || await api('api/channels'); } catch (e) { document.getElementById('ch').textContent = 'Could not load channels: ' + e.message; return; }
  if (mine !== route) return;
  const q = document.getElementById('q'), box = document.getElementById('ch');
  const draw = () => {
    const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
    const hits = channels.filter(c => words.every(w => c.name.toLowerCase().includes(w)));
    const shown = words.length ? hits.slice(0, 200) : hits.filter(c => c.featured).concat(hits.filter(c => !c.featured).slice(0, 60));
    const row = c => `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><div class="t">${esc(c.name)}</div><div class="s">${c.group === 'shows' ? (c.count === 1 ? 'episode' : c.count + ' episodes') : c.count + ' source' + (c.count === 1 ? '' : 's')}</div></a>`;
    const part = (title, items) => items.length ? (title ? `<div class="sec">${title}</div>` : '') + items.map(row).join('') : '';
    const series = shown.filter(c => c.group === 'shows'), live = shown.filter(c => c.group !== 'shows');
    box.className = '';
    box.innerHTML = part(series.length ? 'TV Shows' : '', series) + part(series.length ? 'Live TV' : '', live) +
      (hits.length > shown.length ? `<p class="muted">Search to see all ${hits.length} channels.</p>` : '');
  };
  q.oninput = draw; draw();
}

async function replaysView(league) {
  frame('Replays', false, 'replays'); stop();
  view.innerHTML = '<div class="chips"></div><div id="rep" class="muted">Loading replays...</div>';
  const chips = view.querySelector('.chips'), box = document.getElementById('rep'), mine = route;
  try { replayLeagues = replayLeagues || await api('api/replay_leagues'); } catch (e) { box.textContent = 'Could not load replay leagues.'; return; }
  if (mine !== route) return;
  league = league || (replayLeagues[0]?.id || 'nba');
  chips.innerHTML = replayLeagues.map(l => `<a href="#/replays/${l.id}"><button class="${l.id === league ? 'tab on' : ''}">${esc(l.name)}</button></a>`).join('');
  chips.querySelector('.on')?.scrollIntoView({inline: 'center', block: 'nearest'});
  try {
    const items = await api('api/replays?league=' + encodeURIComponent(league)); if (mine !== route) return;
    box.className = '';
    box.innerHTML = items.length ? items.map(r => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><div class="t">${esc(r.title)}</div><div class="s">${esc(r.day)} · ${r.count} source${r.count === 1 ? '' : 's'}</div></a>`).join('')
      : '<p class="muted">No replays found for this league.</p>';
  } catch (e) { box.textContent = 'Could not load replays: ' + e.message; }
}

async function searchView(initial) {
  frame('Search', false, 'search'); stop();
  view.innerHTML = `<input id="sq" placeholder="Search teams, games, channels, or replays" autocomplete="off" value="${esc(initial || '')}"><div id="sr" class="muted">Type a team, matchup, or channel name.</div>`;
  const sq = document.getElementById('sq'), box = document.getElementById('sr'), mine = route;
  let debounce = null;
  const run = async () => {
    const q = sq.value.trim();
    if (!q) { box.className = 'muted'; box.textContent = 'Type a team, matchup, or channel name.'; return; }
    box.className = 'muted'; box.textContent = 'Searching...';
    try {
      const res = await api('api/search?q=' + encodeURIComponent(q)); if (mine !== route) return;
      let html = '';
      if (res.games?.length) {
        html += '<div class="sec">Live &amp; Upcoming</div>' + res.games.map(g => `<a class="row" href="#/game/${g.league}/${g.id}"><div class="t">${g.state === 'live' ? '<span class="live">LIVE</span>' : ''}${esc(g.title)}</div><div class="s">${esc(g.league.toUpperCase())} · ${new Date(g.start).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'})}${g.tv ? ' · ' + esc(g.tv) : ''}</div></a>`).join('');
      }
      if (res.channels?.length) {
        html += '<div class="sec">Channels</div>' + res.channels.map(c => `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><div class="t">${esc(c.name)}</div><div class="s">${c.count} source${c.count === 1 ? '' : 's'}</div></a>`).join('');
      }
      if (res.replays?.length) {
        html += '<div class="sec">Replays</div>' + res.replays.map(r => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><div class="t">${esc(r.title)}</div><div class="s">${esc(r.day)} · ${r.count} source${r.count === 1 ? '' : 's'}</div></a>`).join('');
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
  const mine = route;
  let rows = [], revision, loading = true, problem = '', markup = '', request = 0;
  let pressing = false;
  const render = () => {
    if (mine !== route || pressing) return;
    const hidden = rows.filter(r => r.hidden).length;
    const checking = rows.filter(r => r.checking).length;
    const sides = new Set(rows.map(r => r.side).filter(s => s && s !== '-'));
    const selected = playback?.revision === revision ? activeSourceIdx : null;
    let visible = rows.filter(r => showFailed || !r.hidden || r.i === selected);
    if (sideFilter !== 'all') visible = visible.filter(r => r.side === sideFilter);
    const cls = row => row.failed ? 'fail' : row.status.startsWith('May lag') ? 'lag' : row.ok ? 'OK' : '';
    const controls = `<div class="bar"><button onclick="refresh(true)" ${loading ? 'disabled' : ''}>Refresh</button>${sides.size > 1 ? `<button class="${sideFilter === 'all' ? 'tab on' : ''}" onclick="filterSources('all')">All</button>${[...sides].map(s => `<button class="${sideFilter === s ? 'tab on' : ''}" onclick="filterSources('${esc(s)}')">${esc(s)}</button>`).join('')}` : ''}<span class="spacer"></span>${isLive ? `<button class="${backupEnabled ? 'tab on' : ''}" onclick="toggleBackup()">Backup: ${backupEnabled ? 'on' : 'off'}</button>` : ''}</div>`;
    const message = loading ? 'Finding sources…' : problem || (checking ? `Checking ${checking} ${checking === 1 ? 'source' : 'sources'}…` : '');
    const next = controls + (message ? `<p class="muted" role="status">${esc(message)}</p>` : '')
      + (visible.length ? visible.map(r => `<button class="row ${selected === r.i ? 'active' : ''}" ${loading ? 'disabled' : ''} onclick="play(${esc(JSON.stringify(query))}, ${r.i}, this, ${isLive}, '${revision}')"><div class="t">${esc(r.name)}</div><div class="s"><span class="${cls(r)}">${esc(r.status)}</span> · ${esc(r.quality)}${r.side !== '-' ? ' · ' + esc(r.side) : ''}${r.detail ? ' · ' + esc(r.detail) : ''}</div></button>`).join('') : !message ? '<p class="muted">No sources available.</p>' : '')
      + (hidden ? `<button onclick="toggleFailed()">${showFailed ? 'Hide' : 'Show'} ${hidden} failed</button>` : '');
    if (next !== markup) view.innerHTML = markup = next;
  };
  const load = async (force = false) => {
    if (mine !== route) return;
    clearTimeout(timer);
    const current = ++request;
    if (force) loading = true;
    render();
    try {
      const data = await api('api/sources?' + query + (force ? '&refresh=1' : ''));
      if (mine !== route || current !== request) return;
      rows = data.sources;
      revision = data.revision;
      problem = '';
    } catch (err) {
      if (mine !== route || current !== request) return;
      problem = 'Could not load sources. ' + err.message;
    }
    loading = false;
    render();
    if (!problem && rows.some(r => r.checking)) timer = setTimeout(load, 2000);
  };
  const release = () => { if (pressing) { pressing = false; setTimeout(render, 0); } };
  view.onpointerdown = () => { pressing = true; };
  view.onpointerup = view.onpointercancel = view.onpointerleave = release;
  window.refresh = load;
  window.filterSources = side => { sideFilter = side; render(); };
  window.toggleFailed = () => { showFailed = !showFailed; render(); };
  window.toggleBackup = () => { backupEnabled = !backupEnabled; try { localStorage.setItem('backup', backupEnabled ? '1' : '0'); } catch (e) {} render(); };
  load();
}

async function play(query, i, button, isLive = true, revision) {
  stop(); activeSourceIdx = i;
  for (const el of view.querySelectorAll('.row')) el.classList.remove('active');
  button.classList.add('active');
  say('Opening ' + button.querySelector('.t').textContent + '...');
  const path = 'api/play?' + query + '&i=' + i + (revision ? '&revision=' + revision : '')
    + (isLive && !backupEnabled ? '&backup=0' : '');
  const session = playback = {path, isLive, revision, retries: 0, userPaused: false, restarting: false};
  try {
    const [data, Hls] = await Promise.all([api(path), browserHls()]);
    if (playback !== session) return;
    session.url = data.url;
    session.note = data.note;
    const progressive = /\.(mp4|m4v|webm|mkv)([?#]|$)/i.test(data.url);
    if (data.subtitles) {
      let track = video.querySelector ? video.querySelector('track') : null;
      if (!track && video.appendChild) {
        track = document.createElement('track');
        track.kind = 'subtitles'; track.label = 'Subtitles'; track.srclang = 'en'; track.default = true;
        video.appendChild(track);
      }
      if (track) track.src = data.subtitles;
    } else if (video.querySelectorAll) video.querySelectorAll('track').forEach(t => t.remove());
    if (progressive) video.src = data.url;
    else if (Hls?.isSupported()) { session.Hls = Hls; startHls(session); }
    else if (video.canPlayType('application/vnd.apple.mpegurl')) video.src = data.url;
    else { say('This browser cannot play HLS video.'); return; }
    jumpLiveBtn.style.display = isLive && !progressive ? 'inline-block' : 'none';
    playerWrap.style.display = 'block';
    requestPlayback(session);
    scrollTo({top: 0, behavior: 'smooth'});
  } catch (e) {
    if (playback === session) { say(e.message + ' Try another source.'); window.refresh?.(); }
  }
}
video.addEventListener('error', () => {
  if (!playback?.url || hls || !video.error) return;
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
  if (!playback?.url) return;
  playback.started = true;
  playback.userPaused = false;
  cancelRetry(playback);
  watchPlayback(playback);
  say('Playing' + (playback.note ? '. ' + playback.note : '.'));
});
for (const event of ['waiting', 'stalled']) {
  video.addEventListener(event, () => {
    if (!playback?.url || playback.userPaused || playback.retryTimer || playback.resolving) return;
    say('Buffering…');
    if (!playback.stallTimer) watchPlayback(playback);
  });
}
video.addEventListener('loadedmetadata', () => {
  if (playback?.resumeAt > 0) {
    video.currentTime = playback.resumeAt;
    delete playback.resumeAt;
  }
});
video.addEventListener('timeupdate', () => {
  if (!playback?.url || video.paused || video.currentTime === playback.position) return;
  playback.position = video.currentTime;
  if (playback.retryTimer && !playback.probing) cancelRetry(playback);
  watchPlayback(playback);
  if (playback.retries) {
    playback.healthySince ??= video.currentTime;
    if (video.currentTime - playback.healthySince >= 15) playback.retries = 0;
  }
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) watchPlayback(playback); });

function go() {
  route++; clearTimeout(timer); say('');
  const parts = location.hash.replace(/^#\/?/, '').split('/');
  if (parts[0] === 'tv') return tvList();
  if (parts[0] === 'replays') return replaysView(parts[1]);
  if (parts[0] === 'search') return searchView(parts[1] ? decodeURIComponent(parts[1]) : '');
  if (parts[0] === 'league') return sports(parts[1], parts[2]);
  if (parts[0] === 'game') return sources(`league=${parts[1]}&game=${parts[2]}` + (parts[3] ? `&day=${parts[3]}` : ''), 'Sources', 'sports', true);
  if (parts[0] === 'channel') return sources('channel=' + parts[1], decodeURIComponent(parts[1]), 'tv', true);
  if (parts[0] === 'replay') return sources('replay=' + parts[1], decodeURIComponent(parts[2] || 'Replay'), 'replays', false);
  return sports();
}
addEventListener('hashchange', go); go();
</script></body></html>
'''
