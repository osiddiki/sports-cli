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
import os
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

from . import telemetry, app, appletv, providers, relay, remote, replays, shows, smart_search, tv, webauth

PORT = 8765
TV_PORT_OFFSET = 1  # the home-network port that serves only TV links, next to the page's port
MIN_VISIBLE = app.MIN_VISIBLE_SOURCES
CHANNEL_TTL = 600
PROXY_LIMIT = 8000
URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')
COMPRESSIBLE_ROUTES = {'api/leagues', 'api/games', 'api/channels', 'api/sources', 'api/replays', 'api/search'}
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
    Api('api/sources', SESSION, lambda web, query: {'sources': web.listing(query).rows()}),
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

    def __init__(self, config, token):
        self.token, self.config = token, config
        self.player = app.App(None, config)
        self.lock = threading.Lock()
        self.listings, self.proxied = {}, OrderedDict()
        self.tv_links = OrderedDict()  # random link -> {'keys': OrderedDict of proxy keys, 'made', 'used'}
        self.games, self.channels = {}, (0, [])
        self.game_cache, self.game_threads, self.replay_cache = {}, {}, {}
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

    GAME_TTL = 20

    def _load_games(self, key, league, day):
        try: games = app.get_games(day, league)
        except Exception: games = (self.game_cache.get(key) or (0, []))[1]
        with self.lock:
            self.game_cache[key] = (time.monotonic(), games)
            self.games.update({(league, game.id): game for game in games})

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
        with self.lock:
            for game in grouped:
                rid = hashlib.sha256(json.dumps(game.identity).encode()).hexdigest()[:16]
                self.replay_games[rid] = game
                self.replay_games.move_to_end(rid)
                while len(self.replay_games) > 250:
                    self.replay_games.popitem(last=False)
                out.append({'id': rid, 'title': game.title, 'day': replays.day_heading(game.date),
                            'count': len(replays.listings_of(game))})
            self.replay_cache[league] = (time.monotonic(), out)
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
            channels, _ = tv.fast_directory()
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

    AUTO_TRIES = 4    # sources one tap on Watch now goes through before it gives up
    AUTO_WAIT = 5     # seconds it waits for sources to pass their checks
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
        return sorted(indices, key=lambda i: (i in skip, fits(i), self.height_of(found, i) if fits(i) == 2 else 0, rank(i)))

    def play_auto(self, query):
        """One tap: play the best source, moving past any that will not open."""
        found = self.listing(query)
        side = str(query.get('side', '')).lower()
        cap = int(query.get('cap') or 0) or (self.REMOTE_CAP if self.tv_links_on else 0)
        skip = {int(i) for i in str(query.get('skip', '')).split(',') if i.isdigit()}
        deadline = time.monotonic() + self.AUTO_WAIT
        while time.monotonic() < deadline:
            order = self.auto_order(found, side, cap, skip)
            waiting = [self.height_of(found, i) for i in order if found.checks.get(i, (None,))[0] == 'checking']
            passed = [self.height_of(found, i) for i in order if found.checks.get(i, (None,))[0] == 'OK']
            # Good enough once nothing sharper (that would fit) is still being checked.
            if not waiting or passed and not any(max(passed) < h and (not cap or h <= cap) for h in waiting): break
            time.sleep(.2)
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
        if query.get('revision', found.revision) != found.revision:
            raise ValueError('The source list changed. Refresh it and choose a source again.')
        index = int(query['i'])
        feed = found.feeds[index]
        if feed.kind == 'file':
            return self.local_session(feed)

        backups = self.backups(found, index, limit=4, cap=int(query.get('cap') or 0)) if (found.live and query.get('backup') != '0') else []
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

    def register(self, url, headers, suffix, *, allow_local=False, prefix=None, reached=None):
        if not self._local_target(url, allow_local=allow_local):
            if not providers.public_url(url, any_port=True, require_dns=True):
                raise ValueError('non-public proxy target rejected')
        key = hashlib.sha256(json.dumps([url, headers], sort_keys=True).encode()).hexdigest()[:32]
        with self.lock:
            self.proxied[key] = (url, dict(headers))
            self.proxied.move_to_end(key)
            while len(self.proxied) > PROXY_LIMIT:
                self.proxied.popitem(last=False)
        if reached is not None: reached(key)
        return f'{prefix or f"/{self.token}/p/"}{key}{suffix}'

    def proxy(self, key, prefix=None, reached=None):
        with self.lock:
            target = self.proxied.get(key)
            if not target: raise KeyError('stream expired; choose the source again')
            self.proxied.move_to_end(key)
        url, headers = target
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
        data = relay._download(url, headers=headers, timeout=20)
        if data.lstrip()[:7] == b'#EXTM3U':
            return self.rewrite(data.decode('utf8', 'replace'), url, headers, prefix=prefix, reached=reached), 'application/vnd.apple.mpegurl'
        try: return relay.unwrap_segment(data), 'video/mp2t'
        except ValueError: return data, 'application/octet-stream'

    def rewrite(self, text, base, headers, *, allow_local=False, prefix=None, reached=None):
        def link(uri, line):
            target = urllib.parse.urljoin(base, uri.strip())
            playlist = '.m3u8' in urllib.parse.urlsplit(target).path or line.startswith('#EXT-X-STREAM-INF') \
                or line.startswith('#EXT-X-I-FRAME') or line.startswith('#EXT-X-MEDIA')
            return self.register(target, headers, '.m3u8' if playlist else '.ts', allow_local=allow_local,
                                 prefix=prefix, reached=reached)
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
<meta name="robots" content="noindex"><meta name="theme-color" content="#0b0d10"><meta name="color-scheme" content="dark">
<title>Sign in · Sports CLI</title>
<style>:root{color-scheme:dark;--bg:#0b0d10;--surface:#14171c;--line:rgba(255,255,255,.1);--text:#eef1f5;--muted:#9aa3af;--accent:#6aa6ff;--ease-out:cubic-bezier(.23,1,.32,1)}
*{box-sizing:border-box}
html{-webkit-tap-highlight-color:transparent;-webkit-text-size-adjust:100%}
body{margin:0;min-height:100svh;display:grid;place-items:center;background:radial-gradient(120% 70% at 50% 0%,#151b24 0%,#0b0d10 62%);color:var(--text);font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased;padding:max(24px,env(safe-area-inset-top,0px)) max(20px,env(safe-area-inset-right,0px)) max(24px,env(safe-area-inset-bottom,0px)) max(20px,env(safe-area-inset-left,0px))}
form{width:min(360px,100%);display:grid;gap:14px;padding:26px 22px 22px;background:var(--surface);border:1px solid var(--line);border-radius:20px;box-shadow:0 28px 70px -30px rgba(0,0,0,.85)}
.mark{width:42px;height:42px;display:grid;place-items:center;border-radius:12px;background:rgba(106,166,255,.14);color:var(--accent);margin-bottom:14px}
.mark svg{width:22px;height:22px;fill:currentColor}
h1{font-size:24px;line-height:1.15;letter-spacing:-.02em;margin:0;font-weight:650}
.lead{margin:5px 0 2px;font-size:14px;line-height:1.45;color:var(--muted)}
.err{margin:0;padding:10px 12px;border-radius:11px;font-size:14px;line-height:1.4;color:#ffb4b4;background:rgba(255,107,107,.12);border:1px solid rgba(255,107,107,.28)}
input[type=password]{width:100%;height:48px;padding:0 14px;border-radius:12px;border:1px solid var(--line);background:#0e1116;color:var(--text);font:inherit;font-size:16px;outline:none;transition:border-color 160ms var(--ease-out),box-shadow 160ms var(--ease-out)}
input[type=password]::placeholder{color:#6b7480}
input[type=password]:focus{border-color:rgba(106,166,255,.6);box-shadow:0 0 0 3px rgba(106,166,255,.16)}
button{height:48px;border:0;border-radius:12px;background:var(--accent);color:#07111f;font:inherit;font-size:16px;font-weight:650;cursor:pointer;touch-action:manipulation;-webkit-user-select:none;user-select:none;transition:transform 140ms var(--ease-out),filter 140ms var(--ease-out)}
button:active{transform:scale(.98);filter:brightness(.94)}
@media (hover:hover) and (pointer:fine){button:hover{filter:brightness(1.08)}}
@media (prefers-reduced-motion:reduce){button:active{transform:none}}
</style></head><body>
<form method="post" action="/login">
<span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M8 5.5v13L19 12z"/></svg></span>
<div><h1>Sports CLI</h1><p class="lead">Enter the password to open the app.</p></div>
__NOTE__
<input type="password" name="password" placeholder="Password" aria-label="Password" autocomplete="current-password" autofocus required maxlength="256" enterkeyhint="go">
<input type="hidden" name="csrf" value="__CSRF__"><button>Sign in</button></form></body></html>
"""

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
            self.end_headers()
            if not getattr(self, 'head_only', False): self.wfile.write(body)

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
                    browser, legacy = tv_browser(self.headers.get('User-Agent', ''))
                    page = PAGE.replace('<!--BROWSER-->', browser)
                    if legacy or query.get('tv') == '1':
                        head, _, rest = page.partition('<script>')
                        _, _, tail = rest.partition('</script>')
                        page = head + '<script src="tv-compat.js"></script>' + tail
                    logout = LOGOUT.replace('__CSRF__', auth.csrf_for(self.session)) if auth.enabled else ''
                    page = page.replace('<!--LOGOUT-->', logout)
                    return self.reply(200, page.encode(), 'text/html; charset=utf-8', compress=True)
                if path == 'manifest.json': return self.reply(200, MANIFEST.encode(), 'application/manifest+json')
                if path == 'tv-compat.js':
                    with open(__file__.rsplit('/', 1)[0] + '/tv-compat.js', 'rb') as compat:
                        return self.reply(200, compat.read(), 'application/javascript; charset=utf-8', compress=True)
                if path.startswith('media/'):
                    return self.serve_media(urllib.parse.unquote(path[len('media/'):]))
                if path.startswith('p/'):
                    body, kind = web.proxy(path[2:].split('.')[0])
                    return self.reply(200, body, kind)
                if path.startswith('tv/') and path[3:].partition('/')[2].startswith('media/'):
                    try: rel = web.tv_media(path[3:])
                    except LookupError: return self.reply(404, b'Not found', 'text/plain')
                    return self.serve_media(rel)
                if path.startswith('tv/'):
                    try: body, kind = web.tv_stream(path[3:])
                    except LookupError: return self.reply(404, b'Not found', 'text/plain')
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
    lan = lan_address()
    if lan and not auth.enabled and host in ('0.0.0.0', '', '::', lan):
        web.tv_origin = f'http://{lan}:{port}'
    web.tv_links_on = auth.enabled
    if web.tv_links_on: web.restore_tv_links()
    if auth.enabled and lan and os.environ.get('SPORTS_WEB_TV_PORT', '') != '0':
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
                       'background_color': '#0b0d10', 'theme_color': '#0b0d10', 'start_url': '.'})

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
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Sports">
<meta name="theme-color" content="#0b0d10">
<meta name="color-scheme" content="dark">
<link rel="manifest" href="manifest.json">
<title>Sports CLI</title>
<style>
:root{color-scheme:dark;--bg:#0b0d10;--surface:#14171c;--surface2:#1c2128;--line:rgba(255,255,255,.08);--line2:rgba(255,255,255,.15);--text:#eef1f5;--muted:#9aa3af;--faint:#6b7480;--accent:#6aa6ff;--accent-soft:rgba(106,166,255,.14);--ok:#5fd08a;--warn:#e6b450;--bad:#ff6b6b;--ease-out:cubic-bezier(.23,1,.32,1)}
*,*::before,*::after{box-sizing:border-box}
html{background:#0b0d10;-webkit-tap-highlight-color:transparent;-webkit-text-size-adjust:100%;overscroll-behavior-y:none}
body{margin:0;background:#0b0d10;background:var(--bg);color:#eef1f5;color:var(--text);font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
a{color:inherit;text-decoration:none;touch-action:manipulation;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
button{font:inherit;color:inherit;background:none;border:0;padding:0;cursor:pointer;touch-action:manipulation;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
svg{display:block}
h1{margin:0}
input{font:inherit}
a:focus,button:focus,input:focus,video:focus{outline:2px solid #6aa6ff;outline-offset:2px}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.ico{width:20px;height:20px;flex:none;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.chev{width:18px;height:18px;color:var(--faint)}
header{position:sticky;top:0;z-index:30;padding-top:env(safe-area-inset-top,0px);background:rgba(11,13,16,.82);backdrop-filter:blur(20px) saturate(160%);-webkit-backdrop-filter:blur(20px) saturate(160%);border-bottom:1px solid rgba(255,255,255,.06)}
.hdr{max-width:680px;margin:0 auto;display:flex;align-items:center;gap:6px;min-height:54px;padding:8px 16px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
h1#title{flex:1;min-width:0;font-size:20px;font-weight:650;letter-spacing:-.015em;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.icon{display:none;width:38px;height:38px;align-items:center;justify-content:center;place-items:center;border-radius:999px;color:var(--text);margin-left:-8px;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out)}
.icon:active{transform:scale(.9);background:rgba(255,255,255,.07)}
.logout-form{display:flex;margin:0;flex:none}
.logout-form .tab{display:inline-flex;align-items:center;justify-content:center;min-height:32px;padding:0 12px;border-radius:999px;border:1px solid var(--line);background:transparent;color:var(--muted);font-size:12.5px;font-weight:600;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.logout-form .tab:active{transform:scale(.96);background:rgba(255,255,255,.06)}
main{display:block;max-width:680px;margin:0 auto;padding:12px 16px 96px;padding:12px 16px calc(96px + env(safe-area-inset-bottom,0px));padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
.chips{display:flex;gap:8px;overflow-x:auto;overscroll-behavior-x:contain;scrollbar-width:none;padding:2px 0 12px;margin:0}
.chips::-webkit-scrollbar{display:none}
@media (min-width:560px){.chips{flex-wrap:wrap;overflow:visible}}
.chip{flex:none;display:inline-flex;align-items:center;height:36px;padding:0 14px;border-radius:999px;background:var(--surface);border:1px solid var(--line);color:var(--muted);font-size:13.5px;font-weight:600;white-space:nowrap;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),border-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.chip.on{background:var(--text);border-color:var(--text);color:#0b0d10}
.chip:active{transform:scale(.96)}
.chipmsg{font-size:13px;color:var(--muted);padding:8px 2px}
.datebar{display:flex;align-items:center;gap:8px;margin:0 0 12px}
.date-label{flex:1;text-align:center;font-size:14px;font-weight:600;letter-spacing:-.005em;font-variant-numeric:tabular-nums;white-space:nowrap}
.datebar .icon{display:inline-flex;display:grid;width:38px;height:38px;margin:0;background:var(--surface);border:1px solid var(--line);color:var(--text)}
.datebar .icon .ico{width:18px;height:18px}
.datebar .icon:active{transform:scale(.92);background:var(--surface2)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;height:38px;padding:0 12px;border-radius:999px;border:1px solid var(--line);background:var(--surface);color:var(--text);font-size:13.5px;font-weight:600;white-space:nowrap;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),border-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.btn:active{transform:scale(.96)}
.btn:disabled{opacity:.5}
.btn.sm{height:34px;padding:0 12px;font-size:13px}
.btn .ico{width:16px;height:16px}
.spin{animation:spin .9s linear infinite}
.search{position:relative;margin:0 0 6px}
.search>.ico{position:absolute;left:13px;top:50%;margin-top:-9px;width:18px;height:18px;color:var(--faint);pointer-events:none}
.search input{width:100%;height:46px;padding:0 44px 0 40px;border-radius:14px;border:1px solid var(--line);background:var(--surface);color:var(--text);font-size:16px;outline:none;-webkit-appearance:none;appearance:none;transition:border-color 160ms var(--ease-out),box-shadow 160ms var(--ease-out)}
.search input::placeholder{color:var(--faint)}
.search input:focus{border-color:rgba(106,166,255,.55);box-shadow:0 0 0 3px rgba(106,166,255,.15)}
.search input::-webkit-search-cancel-button,.search input::-webkit-search-decoration{-webkit-appearance:none;display:none}
.search .clear{display:none;position:absolute;right:6px;top:50%;width:34px;height:34px;margin-top:-17px;align-items:center;justify-content:center;place-items:center;border-radius:999px;color:var(--muted);transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out)}
.search .clear:active{transform:scale(.9);background:rgba(255,255,255,.06)}
.search .clear .ico{width:16px;height:16px}
.search.has .clear{display:inline-flex;display:grid}
.sec{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin:0;padding:18px 4px 8px;font-size:11.5px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.sec>span:first-child{white-space:nowrap}
.sec-note{min-width:0;font-size:11.5px;font-weight:500;letter-spacing:.01em;text-transform:none;color:var(--muted);opacity:.95;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.list{background:var(--surface);border:1px solid var(--line);border-radius:16px;overflow:hidden}
.row{position:relative;display:flex;align-items:center;gap:10px;width:100%;min-height:66px;padding:12px 14px;border:0;background:transparent;color:var(--text);text-align:left;font:inherit;transition:background-color 140ms var(--ease-out)}
.row+.row::before{content:"";position:absolute;top:0;left:14px;right:14px;height:1px;background:var(--line);pointer-events:none}
.row:active{background:rgba(255,255,255,.055)}
.row:disabled{opacity:.5}
.row.active{background:rgba(106,166,255,.1);box-shadow:inset 2px 0 0 var(--accent)}
.row-body{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px}
.t{font-size:15.5px;font-weight:600;line-height:1.3;letter-spacing:-.005em;overflow-wrap:anywhere}
.s{font-size:13px;line-height:1.35;color:var(--muted);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.tile{width:40px;height:40px;border-radius:11px;display:flex;display:grid;align-items:center;justify-content:center;place-items:center;flex:none}
.tile .ico{width:20px;height:20px}
.tile.sh{background:var(--accent-soft);color:#9dc0ff}
.tile.sh .ico{fill:currentColor;stroke:none}
.tile.ch{background:rgba(255,255,255,.05);color:#a7b0bc}
.badge{display:inline-flex;align-items:center;gap:5px;font-size:10.5px;font-weight:700;letter-spacing:.06em;padding:2px 6px;border-radius:6px;vertical-align:1px;margin-right:7px}
.badge.live{color:#ffb3b3;background:rgba(255,92,92,.16)}
.badge.live i{width:5px;height:5px;border-radius:50%;background:#ff5c5c}
.sdot{width:8px;height:8px;border-radius:50%;flex:none;background:#7d8794}
.sdot.ok{background:var(--ok)}.sdot.lag{background:var(--warn)}.sdot.fail{background:var(--bad)}.sdot.wait{background:#7d8794}
.st{font-weight:600}
.st.ok{color:var(--ok)}.st.lag{color:var(--warn)}.st.fail{color:var(--bad)}.st.wait{color:var(--muted)}
.watch{width:100%;height:48px;font-size:16px;margin:4px 0 6px}
.toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin:0 0 8px}
.seg{display:inline-flex;padding:2px;gap:2px;border:1px solid var(--line);border-radius:999px;background:var(--surface)}
.segb{display:inline-flex;align-items:center;height:30px;padding:0 8px;border-radius:999px;font-size:12.5px;font-weight:600;color:var(--muted);white-space:nowrap;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.segb.on{background:var(--text);color:#0b0d10}
.segb:active{transform:scale(.95)}
.toggle{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 9px;border-radius:999px;border:1px solid var(--line);background:var(--surface);color:var(--muted);font-size:12.5px;font-weight:600;white-space:nowrap;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),border-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.toggle.on{color:var(--accent);border-color:rgba(106,166,255,.34);background:var(--accent-soft)}
.toggle:active{transform:scale(.96)}
.tdot{width:6px;height:6px;border-radius:50%;background:currentColor}
.note{display:flex;align-items:center;gap:6px;min-height:20px;margin:0 2px 8px;font-size:13px;line-height:1.35;color:var(--muted);overflow-wrap:anywhere}
.note.bad{color:#ffb4b4}
.more{display:flex;align-items:center;justify-content:center;width:100%;min-height:44px;margin-top:10px;padding:10px 14px;border-radius:13px;border:1px solid var(--line);background:var(--surface);color:var(--muted);font-size:13px;font-weight:600;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.more:active{transform:scale(.985);background:var(--surface2)}
.hint{font-size:12.5px;line-height:1.45;color:var(--muted);opacity:.9;text-align:center;margin:12px 4px 0;overflow-wrap:anywhere}
.empty{display:flex;flex-direction:column;align-items:center;text-align:center;padding:38px 18px;gap:6px}
.empty-ico{width:48px;height:48px;border-radius:15px;background:var(--surface);border:1px solid var(--line);display:flex;display:grid;align-items:center;justify-content:center;place-items:center;color:var(--muted);margin-bottom:6px}
.empty-ico .ico{width:22px;height:22px}
.empty strong{font-size:15px;font-weight:600;letter-spacing:-.005em;overflow-wrap:anywhere}
.empty p{font-size:13.5px;line-height:1.45;color:var(--muted);max-width:34ch;margin:0;overflow-wrap:anywhere}
.empty .btn{margin-top:10px}
.skrow{position:relative;display:flex;align-items:center;gap:10px;min-height:66px;padding:12px 14px}
.skrow+.skrow::before{content:"";position:absolute;top:0;left:14px;right:14px;height:1px;background:var(--line)}
.sklines{flex:1;display:flex;flex-direction:column;gap:9px}
.sk{background:var(--surface2);border-radius:6px;animation:pulse 1.4s ease-in-out infinite}
.sk1{height:13px;width:58%;max-width:210px;border-radius:5px}
.sk2{height:10px;width:34%;max-width:120px}
.sktile{width:40px;height:40px;border-radius:11px;flex:none}
.skdot{width:8px;height:8px;border-radius:50%;flex:none}
.skchip{width:64px;height:36px;border-radius:999px;flex:none;display:inline-block}
#player-wrap{display:none;margin:0 0 12px;animation:rise .24s var(--ease-out)}
video{display:block;width:100%;aspect-ratio:16/9;background:#000;border-radius:16px;border:1px solid var(--line);object-fit:contain}
#cast{display:none;align-items:center;gap:6px;height:36px;margin:10px 0 0 8px;padding:0 13px;border-radius:999px;border:1px solid var(--line);background:var(--surface);color:var(--text);font-size:13px;font-weight:600}
#cast-panel{display:none;margin-top:10px;padding:10px;border:1px solid var(--line);border-radius:12px;background:var(--surface)}
#cast-panel button{display:block;width:100%;margin:6px 0;padding:10px;border-radius:10px;border:1px solid var(--line);background:transparent;color:var(--text);font-size:15px;text-align:left}
#cast-panel input{width:6em;font-size:22px;letter-spacing:.2em;padding:6px;margin:6px 0}
#jump-live{display:none;align-items:center;gap:6px;height:36px;margin-top:10px;padding:0 13px;border-radius:999px;border:1px solid var(--line);background:var(--surface);color:var(--text);font-size:13px;font-weight:600;transition:transform 140ms var(--ease-out),background-color 140ms var(--ease-out)}
#jump-live .ico{width:16px;height:16px;color:var(--accent)}
#jump-live:active{transform:scale(.96);background:var(--surface2)}
#status{font-size:13px;line-height:1.4;color:var(--muted);margin:8px 2px 10px}
#status:empty{display:none}
.tabs{position:fixed;left:0;right:0;bottom:0;z-index:30;padding-bottom:env(safe-area-inset-bottom,0px);background:rgba(11,13,16,.86);backdrop-filter:blur(20px) saturate(160%);-webkit-backdrop-filter:blur(20px) saturate(160%);border-top:1px solid rgba(255,255,255,.07)}
.tabs-in{max-width:680px;margin:0 auto;display:flex;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));padding-left:max(6px,env(safe-area-inset-left,0px));padding-right:max(6px,env(safe-area-inset-right,0px))}
.tabs .tab{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;min-height:54px;padding:9px 0 7px;color:#87909d;font-size:11px;font-weight:600;letter-spacing:.01em;border-radius:12px;transition:color 140ms var(--ease-out),transform 140ms var(--ease-out)}
.tabs .tab .ico{width:22px;height:22px}
.tabs .tab.on{color:var(--text)}
.tabs .tab.on .ico{color:var(--accent)}
.tabs .tab:active{transform:scale(.93)}
@keyframes pulse{50%{opacity:.42}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes rise{from{opacity:0;transform:translateY(6px) scale(.985)}}
@media (hover:hover) and (pointer:fine){
.row:hover{background:rgba(255,255,255,.035)}
.row.active:hover{background:rgba(106,166,255,.13)}
.row:disabled:hover{background:transparent}
.chip:hover,.btn:not(:disabled):hover,.more:hover{background:var(--surface2);color:var(--text)}
.chip.on:hover{background:var(--text);color:#0b0d10}
.icon:hover,.search .clear:hover,.logout-form .tab:hover{background:rgba(255,255,255,.06);color:var(--text)}
.datebar .icon:hover{background:var(--surface2)}
.tabs .tab:hover{color:var(--text)}
.segb:hover{color:var(--text)}
.segb.on:hover{color:#0b0d10}
.toggle:hover{color:var(--text)}
.toggle.on:hover{color:var(--accent)}
#jump-live:hover{background:var(--surface2)}
}
@media (prefers-reduced-motion:reduce){
.sk,.spin,#player-wrap{animation:none}
.icon:active,.chip:active,.btn:active,.segb:active,.toggle:active,.more:active,.tabs .tab:active,.logout-form .tab:active,.search .clear:active,#jump-live:active{transform:none}
}
@media (prefers-reduced-transparency:reduce){
header,.tabs{background:var(--bg);backdrop-filter:none;-webkit-backdrop-filter:none}
}
@media (min-width:800px) and (min-height:480px){
 .hdr,main,.tabs-in{max-width:1120px}
 .tabs .tab{font-size:15px;min-height:62px}
 h1#title{font-size:24px}
 .row .t{font-size:18px}.row .s{font-size:15px}
}
@supports not (color:var(--text)){
 .list,.chip,.btn,.search input,.empty-ico,.more{background:#14171c;border-color:#30363d;color:#eef1f5}
 .chip.on,.segb.on{background:#eef1f5;color:#0b0d10}
 .row,.tabs .tab.on{color:#eef1f5}
 .s,.hint,.sec,.empty p,#status,.logout-form .tab{color:#a1aab4}
}
</style></head><body>
<header><div class="hdr">
<button type="button" id="back" class="icon" data-act="back" aria-label="Back"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="m15 6-6 6 6 6"/></svg></button>
<h1 id="title">Sports</h1>
<!--LOGOUT-->
</div></header>
<main>
<div id="player-wrap"><video id="video" controls playsinline autoplay x-webkit-airplay="allow"></video><button type="button" id="jump-live" data-act="live"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12h15M13 6l6 6-6 6"/></svg>Jump to live</button><button type="button" id="cast" data-act="cast"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 17H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-1"/><path d="m8 21 4-5 4 5z"/></svg>Play on TV</button><div id="cast-panel"></div></div>
<div id="status" role="status" aria-live="polite">Starting Sports CLI. If this stays here, try <a style="text-decoration:underline" href="?tv=1">TV compatibility mode</a>. Browser: <!--BROWSER-->.</div>
<div id="view"></div>
</main>
<nav class="tabs" aria-label="Sections"><div class="tabs-in">
<a class="tab" id="tab-sports" href="#/"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4h10v5a5 5 0 0 1-10 0z"/><path d="M7 6H4v2a3 3 0 0 0 3 3M17 6h3v2a3 3 0 0 1-3 3M8 21h8M12 17v4"/></svg><span>Sports</span></a>
<a class="tab" id="tab-tv" href="#/tv"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="6" width="18" height="12" rx="2.5"/><path d="M8 21h8M12 18v3"/></svg><span>TV</span></a>
<a class="tab" id="tab-replays" href="#/replays"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12a9 9 0 1 0 2.6-6.4L3 8"/><path d="M3 3v5h5"/><path d="M12 8v4l3 2"/></svg><span>Replays</span></a>
<a class="tab" id="tab-search" href="#/search"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><span>Search</span></a>
</div></nav>
<script>
const view = document.getElementById('view'), statusLine = document.getElementById('status'), video = document.getElementById('video'), playerWrap = document.getElementById('player-wrap'), jumpLiveBtn = document.getElementById('jump-live'), castBtn = document.getElementById('cast'), castPanel = document.getElementById('cast-panel');
let hls = null, timer = null, channels = null, channelMap = null, leagues = null, replayLeagues = null, showFailed = false, sideFilter = 'all', route = 0, tvQuery = '';
function readPreference(key) {
  try { return window.localStorage.getItem(key); } catch (e) { return null; }
}
function writePreference(key, value) {
  try { window.localStorage.setItem(key, value); } catch (e) {}
}
function scrollSelectedChip(chips) {
  const selected = chips.querySelector('.on');
  if (selected) chips.scrollLeft += selected.getBoundingClientRect().left - chips.getBoundingClientRect().left;
}
let backupEnabled = readPreference('backup') !== '0';
let playback = null, activeSourceIdx = null, viewActions = {}, lastHash = null;
const searchCache = new Map(), titles = new Map(), scrollPos = new Map();
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const dec = s => { try { return decodeURIComponent(s || ''); } catch (e) { return s || ''; } };
const P = {
  back: '<path d="m15 6-6 6 6 6"/>',
  chev: '<path d="m9 6 6 6-6 6"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  play: '<path d="M8 5.5v13L19 12z" fill="currentColor" stroke="none"/>',
  tv: '<rect x="3" y="6" width="18" height="12" rx="2.5"/><path d="M8 21h8M12 18v3"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  cal: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v4M16 3v4M3 10h18"/>',
  replay: '<path d="M3 12a9 9 0 1 0 2.6-6.4L3 8"/><path d="M3 3v5h5"/><path d="M12 8v4l3 2"/>',
  alert: '<path d="M12 3 2.5 20h19z"/><path d="M12 10v4M12 17.2v.1"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.6-6.4"/><path d="M21 3v6h-6"/>',
};
const svg = (p, cls = '') => `<svg class="ico${cls ? ' ' + cls : ''}" viewBox="0 0 24 24" aria-hidden="true">${p}</svg>`;
const reduceMotion = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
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
// A smart TV says it plays HLS, but its built-in player gives up on a source switch or a gap; hls.js recovers.
function smartTv() { return /Tizen|SMART-TV|SmartTV|Web0S|webOS|NetCast|HbbTV|VIDAA|BRAVIA/i.test(navigator.userAgent); }
function browserHls() {
  const safari = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Safari\//.test(navigator.userAgent) && !/Chrome|Chromium|Android/.test(navigator.userAgent));
  if (safari || (nativeHls() && !smartTv())) return Promise.resolve(null);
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
    const el = document.getElementById('tab-' + name);
    el.classList.toggle('on', tab === name);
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
  return !!video.webkitCurrentPlaybackTargetIsWireless || video.remote?.state === 'connected';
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
    if (!document.hidden) retryPlayback(session, true, true);
  }, 12000);
}
function jumpLive() {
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
  if (viewActions.recheck) viewActions.recheck();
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
      session.note = data.note;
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
  const player = hls = new Hls({liveSyncDurationCount: 3});
  player.on(Hls.Events.ERROR, (_, error) => {
    if (hls === player && error.fatal) report('hls_error', {type: error.type, details: error.details});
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
const section = (title, note, body) => body ? `<h2 class="sec"><span>${esc(title)}</span><span class="sec-note">${esc(note || '')}</span></h2>${body}` : '';
const empty = (icon, title, sub = '', action = '') => `<div class="empty"><span class="empty-ico">${icon}</span><strong>${esc(title)}</strong>${sub ? `<p>${esc(sub)}</p>` : ''}${action}</div>`;
const skrow = kind => `<div class="skrow">${kind === 'tile' ? '<span class="sk sktile"></span>' : kind === 'dot' ? '<span class="sk skdot"></span>' : ''}<div class="sklines"><span class="sk sk1"></span><span class="sk sk2"></span></div></div>`;
const skeleton = (n, kind = '') => `<div class="list sklist" aria-hidden="true">${Array(n).fill(0).map(() => skrow(kind)).join('')}</div>`;
const chipsSkeleton = () => [64, 52, 74, 58].map(w => `<span class="sk skchip" style="width:${w}px"></span>`).join('');
const chipsHtml = (items, active, href) => items.map(l => `<a class="chip${l.id === active ? ' on' : ''}" href="${href(l)}">${esc(l.name)}</a>`).join('');
const channelRow = c => {
  const shows = c.group === 'shows', n = c.count == null ? 1 : c.count;
  const meta = shows ? (n === 1 ? 'Episode' : n + ' episodes') : n + ' source' + (n === 1 ? '' : 's');
  return `<a class="row" href="#/channel/${encodeURIComponent(c.name)}"><span class="tile ${shows ? 'sh' : 'ch'}">${shows ? svg(P.play) : svg(P.tv)}</span><span class="row-body"><span class="t">${esc(c.name)}</span><span class="s">${meta}</span></span>${svg(P.chev, 'chev')}</a>`;
};
const gameRow = (g, href) => `<a class="row" href="${href}"><span class="row-body"><span class="t">${g.state === 'live' ? '<span class="badge live"><i></i>LIVE</span>' : ''}${esc(g.title)}</span><span class="s">${esc(when(g.start))}${g.tv ? ' · ' + esc(g.tv) : ''}</span></span>${svg(P.chev, 'chev')}</a>`;
const replayRow = r => `<a class="row" href="#/replay/${encodeURIComponent(r.id)}/${encodeURIComponent(r.title)}"><span class="row-body"><span class="t">${esc(r.title)}</span><span class="s">${esc(r.day)} · ${r.count} source${r.count === 1 ? '' : 's'}</span></span>${svg(P.chev, 'chev')}</a>`;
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
  view.innerHTML = `<div class="chips">${leagues ? chipsHtml(leagues, league, l => `#/league/${l.id}/${day}`) : chipsSkeleton()}</div>`
    + `<div class="datebar"><a class="icon" href="#/league/${league}/${shiftDay(day, -1)}" aria-label="Previous day">${svg(P.back)}</a><span class="date-label">${esc(formatDay(day))}</span><a class="icon" href="#/league/${league}/${shiftDay(day, 1)}" aria-label="Next day">${svg(P.chev)}</a>${day !== today ? `<a class="btn sm" href="#/league/${league}">Today</a>` : ''}</div>`
    + `<div id="games">${skeleton(3)}</div>`;
  const chips = view.querySelector('.chips'), list = document.getElementById('games');
  if (leagues) scrollSelectedChip(chips);
  else api('api/leagues').then(data => {
    if (mine !== route) return;
    leagues = data;
    chips.innerHTML = chipsHtml(leagues, league, l => `#/league/${l.id}/${day}`);
    scrollSelectedChip(chips);
  }).catch(() => { if (mine === route) chips.innerHTML = '<span class="chipmsg">Could not load leagues.</span>'; });
  try {
    const games = await api('api/games?league=' + encodeURIComponent(league) + '&day=' + encodeURIComponent(day));
    if (mine !== route) return;
    for (const g of games) titles.set(league + '/' + g.id, g.title);
    list.innerHTML = games.length
      ? `<div class="list">${games.map(g => gameRow(g, `#/game/${league}/${g.id}/${day}`)).join('')}</div>`
      : empty(svg(P.cal), day === today ? 'No games today' : 'No games on ' + formatDay(day), 'Try another day or league.', day !== today ? `<a class="btn" href="#/league/${league}">Go to today</a>` : '');
  } catch (e) {
    if (mine === route) list.innerHTML = empty(svg(P.alert), "Couldn't load games", e.message, RETRY);
  }
  if (mine === route) settle(h);
}
async function tvList() {
  frame('Live TV', false, 'tv'); stop();
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="search">${svg(P.search)}<input id="q" type="search" placeholder="Search channels and shows" aria-label="Search channels and shows" autocomplete="off" autocapitalize="none" spellcheck="false" enterkeyhint="search"><button type="button" class="clear" data-act="clear-q" aria-label="Clear search">${svg(P.x)}</button></div><div id="ch"></div>`;
  const q = document.getElementById('q'), box = document.getElementById('ch');
  q.value = tvQuery; q.parentNode.classList.toggle('has', !!tvQuery);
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
      if (series.length > ss.length) html += showLimit < 300 ? `<button type="button" class="more" data-act="tv-more" data-k="s">Show more episodes (${fmt(series.length - ss.length)})</button>` : '<p class="hint">Too many episodes to list — search to narrow.</p>';
    }
    if (live.length) {
      html += section('Live TV', `${fmt(live.length)} channel${live.length === 1 ? '' : 's'}`, `<div class="list">${ls.map(channelRow).join('')}</div>`);
      if (live.length > ls.length) html += liveLimit < 300 ? `<button type="button" class="more" data-act="tv-more" data-k="l">Show more channels (${fmt(live.length - ls.length)})</button>` : '<p class="hint">Too many channels to list — search to narrow.</p>';
    }
    if (!series.length && !live.length) {
      html = raw ? empty(svg(P.search), `No channels match “${raw}”`, 'Check the spelling, or try a broader name.', CLEAR) : empty(svg(P.tv), 'No channels available', 'The channel directory is empty right now.');
    } else if (!words.length && channels.length > ss.length + ls.length) {
      html += `<p class="hint">Type to search all ${fmt(channels.length)} channels and shows.</p>`;
    }
    box.innerHTML = html;
  };
  const reset = () => { showLimit = 30; liveLimit = 60; };
  q.oninput = () => { reset(); tvQuery = q.value; q.parentNode.classList.toggle('has', !!q.value); draw(); };
  viewActions = {
    'clear-q': () => { q.value = ''; tvQuery = ''; reset(); q.parentNode.classList.toggle('has', false); q.focus(); draw(); },
    'tv-more': el => { if (el.getAttribute('data-k') === 's') showLimit = Math.min(showLimit + 30, 300); else liveLimit = Math.min(liveLimit + 60, 300); draw(); },
  };
  if (channels) { draw(); settle(h); return; }
  box.innerHTML = skeleton(5, 'tile');
  try {
    const data = await api('api/channels');
    if (mine !== route) return;
    channels = data.map(c => Object.assign({}, c, {lc: c.name.toLowerCase()}));
    channelMap = new Map(channels.map(c => [c.name, c]));
  } catch (e) {
    if (mine === route) { box.innerHTML = empty(svg(P.alert), "Couldn't load channels", e.message, RETRY); settle(h); }
    return;
  }
  draw(); settle(h);
}
async function replaysView(league) {
  frame('Replays', false, 'replays'); stop();
  viewActions = {};
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="chips">${replayLeagues ? chipsHtml(replayLeagues, league || (replayLeagues[0] && replayLeagues[0].id), l => `#/replays/${l.id}`) : chipsSkeleton()}</div><div id="rep">${skeleton(4)}</div>`;
  const chips = view.querySelector('.chips'), box = document.getElementById('rep');
  try {
    if (!replayLeagues) replayLeagues = await api('api/replay_leagues');
  } catch (e) {
    if (mine === route) { box.innerHTML = empty(svg(P.alert), "Couldn't load replay leagues", e.message, RETRY); settle(h); }
    return;
  }
  if (mine !== route) return;
  league = league || (replayLeagues[0] && replayLeagues[0].id) || 'nba';
  chips.innerHTML = chipsHtml(replayLeagues, league, l => `#/replays/${l.id}`);
  scrollSelectedChip(chips);
  try {
    const items = await api('api/replays?league=' + encodeURIComponent(league));
    if (mine !== route) return;
    const shown = items.slice(0, 80);
    box.innerHTML = items.length
      ? `<div class="list">${shown.map(replayRow).join('')}</div>` + (items.length > shown.length ? `<p class="hint">Showing the first 80 of ${fmt(items.length)} replays — use Search to narrow.</p>` : '')
      : empty(svg(P.replay), 'No replays found', 'Try another league.');
  } catch (e) {
    if (mine === route) box.innerHTML = empty(svg(P.alert), "Couldn't load replays", e.message, RETRY);
  }
  if (mine === route) settle(h);
}
async function searchView(initial) {
  frame('Search', false, 'search'); stop();
  const h = location.hash, mine = route;
  view.innerHTML = `<div class="search">${svg(P.search)}<input id="sq" type="search" placeholder="Teams, games, channels, replays" aria-label="Search teams, games, channels, and replays" autocomplete="off" autocapitalize="none" spellcheck="false" enterkeyhint="search" value="${esc(initial || '')}"><button type="button" class="clear" data-act="clear-q" aria-label="Clear search">${svg(P.x)}</button></div><div id="sr"></div>`;
  const sq = document.getElementById('sq'), box = document.getElementById('sr');
  let seq = 0, debounce = null;
  const idle = () => empty(svg(P.search), 'Find anything', 'Search teams, games, channels, or replays.');
  const known = c => (channelMap && channelMap.get(c.name)) || c;
  const localFor = query => channels ? matchChannels(query).slice(0, 40) : null;
  const results = (res, query) => {
    let html = '';
    const chans = res.channels || [], games = res.games || [], reps = res.replays || [];
    if (chans.length) html += section('Channels', `${chans.length} match${chans.length === 1 ? '' : 'es'}`, `<div class="list">${chans.map(c => channelRow(known(c))).join('')}</div>`);
    if (games.length) html += section('Live & Upcoming', `${games.length} game${games.length === 1 ? '' : 's'}`, `<div class="list">${games.map(g => { titles.set(g.league + '/' + g.id, g.title); return gameRow(g, `#/game/${g.league}/${g.id}`); }).join('')}</div>`);
    if (reps.length) html += section('Replays', `${reps.length} replay${reps.length === 1 ? '' : 's'}`, `<div class="list">${reps.map(replayRow).join('')}</div>`);
    return html || empty(svg(P.search), `No matches for “${query}”`, 'Try a team, channel, or league name.', CLEAR);
  };
  const pending = local => (local && local.length
    ? section('Channels', `${local.length} match${local.length === 1 ? '' : 'es'}`, `<div class="list">${local.map(channelRow).join('')}</div>`) + skeleton(2)
    : skeleton(4));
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
      box.innerHTML = empty(svg(P.alert), "Couldn't search", e.message, '<button type="button" class="btn" data-act="retry-search">Try again</button>');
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
    sq.parentNode.classList.toggle('has', !!sq.value);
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
    'clear-q': () => { sq.value = ''; sq.parentNode.classList.toggle('has', false); sq.focus(); onQuery(); },
    'retry-search': () => { const query = sq.value.trim(); if (query) lookup(query); },
  };
  sq.focus();
  if (initial) { sq.parentNode.classList.toggle('has', true); lookup(initial); }
  else { box.innerHTML = idle(); settle(h); }
}
async function sources(query, title, tab, isLive = true) {
  frame(title, true, tab); stop();
  sideFilter = 'all';
  const mine = route;
  let rows = [], revision, loading = true, problem = '', markup = '', request = 0, pressing = false, order = [], shown = {};
  const cls = r => r.failed ? 'fail' : r.status.startsWith('May lag') ? 'lag' : r.ok ? 'ok' : 'wait';
  const row = (r, selected, disabled) => {
    const st = cls(r);
    return `<button type="button" class="row${selected === r.i ? ' active' : ''}" data-act="play" data-q="${esc(query)}" data-i="${r.i}" data-live="${isLive ? 1 : 0}" data-rev="${esc(revision)}"${disabled ? ' disabled' : ''}><span class="sdot ${st}"></span><span class="row-body"><span class="t">${esc(r.name)}</span><span class="s"><span class="st ${st}">${esc(r.status)}</span>${r.quality && r.quality !== '-' ? ' · ' + esc(r.quality) : ''}${r.side && r.side !== '-' ? ' · ' + esc(r.side) : ''}${!r.failed && r.detail ? ' · ' + esc(r.detail) : ''}</span></span>${svg(P.chev, 'chev')}</button>`;
  };
  // Rows keep the place they first had: a check finishing or a source failing changes its label, never the order.
  const settle = (data, sort) => {
    if (sort || data.revision !== revision) { order = []; shown = {}; }
    data.sources.forEach(r => {
      if (order.indexOf(r.i) < 0) order.push(r.i);
      if (!r.hidden) shown[r.i] = true;
    });
    best = data.sources.map(r => r.i);
    rows = data.sources.map(r => Object.assign({}, r, {hidden: r.hidden && !shown[r.i]}))
      .sort((a, b) => order.indexOf(a.i) - order.indexOf(b.i));
    latest = data; revision = data.revision;
  };
  let best = [], latest = null;
  const render = () => {
    if (mine !== route || pressing) return;
    const hidden = rows.filter(r => r.hidden).length;
    const checking = rows.filter(r => r.checking).length;
    const sides = new Set(rows.map(r => r.side).filter(s => s && s !== '-'));
    const selected = playback && playback.revision === revision ? activeSourceIdx : null;
    let visible = rows.filter(r => showFailed || !r.hidden || r.i === selected);
    if (sideFilter !== 'all') visible = visible.filter(r => r.side === sideFilter);
    const busy = loading || checking > 0;
    const controls = `<div class="toolbar"><button type="button" class="btn" data-act="refresh"${loading ? ' disabled' : ''}>${svg(P.refresh, busy ? 'spin' : '')}Refresh</button>${sides.size > 1 ? `<div class="seg"><button type="button" class="segb${sideFilter === 'all' ? ' on' : ''}" data-act="side" data-side="all" aria-pressed="${sideFilter === 'all'}">All</button>${[...sides].map(s => `<button type="button" class="segb${sideFilter === s ? ' on' : ''}" data-act="side" data-side="${esc(s)}" aria-pressed="${sideFilter === s}">${esc(s)}</button>`).join('')}</div>` : ''}${isLive ? `<button type="button" class="toggle${backupEnabled ? ' on' : ''}" data-act="backup" aria-pressed="${backupEnabled}"><span class="tdot"></span>Backup ${backupEnabled ? 'on' : 'off'}</button>` : ''}</div>`;
    const note = loading ? 'Finding sources…' : checking ? `Checking ${checking} ${checking === 1 ? 'source' : 'sources'}…` : (problem && visible.length ? problem : '');
    const unsorted = !checking && !loading && best.join() !== order.join();
    const watch = visible.length > 1 ? `<button type="button" class="btn watch" data-act="watch"${loading ? ' disabled' : ''}>▶ Watch ${sideFilter === 'all' ? 'now' : esc(sideFilter.toLowerCase()) + ' broadcast'}</button><div class="note">Picks the best source and changes it for you if it stalls. Or choose one:${unsorted ? ' <button type="button" class="more" data-act="sort">Best first</button>' : ''}</div>` : '';
    const body = visible.length
      ? watch + `<div class="list">${visible.map(r => row(r, selected, loading)).join('')}</div>`
      : loading ? skeleton(4, 'dot')
      : problem ? empty(svg(P.alert), 'Sources unavailable', problem, '<button type="button" class="btn" data-act="refresh">Try again</button>')
      : empty(svg(P.alert), hidden ? 'No working sources' : 'No sources available', hidden ? 'Show the failed ones below, or refresh to check again.' : 'Nothing to play here right now. Try refreshing.');
    const next = controls + `<div class="note${problem && !loading ? ' bad' : ''}" role="status">${esc(note)}</div>` + body
      + (hidden ? `<button type="button" class="more" data-act="failed">${showFailed ? 'Hide' : 'Show'} ${hidden} failed</button>` : '');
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
      settle(data); problem = '';
    } catch (err) {
      if (mine !== route || current !== request) return;
      problem = 'Could not load sources. ' + err.message;
    }
    loading = false;
    render();
    if (!problem && rows.some(r => r.checking)) timer = setTimeout(load, 2000);
  };
  const release = () => { if (pressing) { pressing = false; setTimeout(render, 0); } };
  // Hold the last render while a finger is down so the tap still lands on the same button.
  view.onpointerdown = () => { pressing = true; };
  view.onpointerup = view.onpointercancel = view.onpointerleave = release;
  viewActions = {
    refresh: () => load(true),
    recheck: () => load(),
    sort: () => { if (latest) settle(latest, true); render(); },
    watch: el => play(query, 'auto', el, isLive),
    side: el => { sideFilter = el.dataset.side || 'all'; render(); },
    failed: () => { showFailed = !showFailed; render(); },
    backup: () => { backupEnabled = !backupEnabled; writePreference('backup', backupEnabled ? '1' : '0'); render(); },
  };
  load();
}
async function play(query, i, button, isLive = true, revision) {
  stop(); activeSourceIdx = i;
  Array.prototype.forEach.call(view.querySelectorAll('.row'), el => el.classList.remove('active'));
  button.classList.add('active');
  say('Opening ' + ((button.querySelector('.t') || {}).textContent || 'source') + '...');
  const auto = i === 'auto';
  const side = auto && sideFilter !== 'all' ? '&side=' + encodeURIComponent(sideFilter.toLowerCase()) : '';
  const path = 'api/play?' + query + '&i=' + i + side + (revision ? '&revision=' + revision : '')
    + (isLive && !backupEnabled ? '&backup=0' : '');
  const session = playback = {path, isLive, revision, auto, cap: auto ? savedCap() : 0, slow: 0, retries: 0, userPaused: false, restarting: false};
  try {
    const hlsLoad = browserHls();
    const data = await api(playPath(session));
    if (playback !== session) return;
    chose(session, data);
    session.url = data.url;
    session.tvUrl = data.tv_url;
    session.note = data.note;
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
    castBtn.style.display = 'inline-flex';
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
  say('Playing' + (playback.note ? '. ' + playback.note : '.'));
});
// What the player saw, for sports --report on the computer serving this page. A pixel request works on old TVs.
var reportBudget = 40, stallStart = 0;
function report(kind, data) {
  if (reportBudget-- <= 0 || typeof Image !== 'function') return;
  var ua = navigator.userAgent || '';
  var body = {kind: 'client_' + kind, device: smartTv() ? 'tv' : /iPhone|iPad/.test(ua) ? 'ios' : /Android/.test(ua) ? 'android' : 'desktop',
    airplay: typeof wireless === 'function' && !!wireless(), live: !!(playback && playback.isLive), player: hls ? 'hls.js' : 'native', ua: ua.slice(0, 160)};
  for (var k in data || {}) body[k] = data[k];
  new Image().src = 'api/telemetry?e=' + encodeURIComponent(JSON.stringify(body));
}
video.addEventListener('loadstart', function () { if (playback && !playback.asked) playback.asked = Date.now(); });
video.addEventListener('playing', function () {
  if (!playback) return;
  if (playback.asked && !playback.reportedStart) { playback.reportedStart = true; report('start', {seconds: (Date.now() - playback.asked) / 1000}); }
  if (stallStart) { var waited = (Date.now() - stallStart) / 1000; stallStart = 0; if (waited > 1) {
    report('stall', {seconds: waited, at: Math.round(video.currentTime)});
    if (playback.auto) {
      playback.stalls = (playback.stalls || []).filter(function (t) { return Date.now() - t < 120000; }).concat(Date.now());
      if (playback.stalls.length >= 2) { playback.stalls = []; lighten(playback, 'stalls'); }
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
    say('Buffering…');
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
  if (!session?.url || hls) return;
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
video.remote?.addEventListener?.('connect', playbackTargetChanged);
video.remote?.addEventListener?.('disconnect', playbackTargetChanged);
document.addEventListener('click', ev => {
  let el = ev.target;
  while (el && (!el.getAttribute || !el.getAttribute('data-act'))) el = el.parentNode;
  if (!el) return;
  const act = el.getAttribute('data-act');
  if (act === 'play') { play(el.getAttribute('data-q'), +el.getAttribute('data-i'), el, el.getAttribute('data-live') !== '0', el.getAttribute('data-rev') || undefined); return; }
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
function renderRoute() {
  Promise.resolve().then(go).catch(() => say('Sports CLI could not open this page. Try reloading or choosing another tab.'));
}
addEventListener('hashchange', renderRoute); renderRoute();
</script></body></html>
'''
