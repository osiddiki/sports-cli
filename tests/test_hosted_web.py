"""Hosted public web page: no login, sealed playback tickets, shared game and replay state."""
import io
import json
import os
import tempfile
import threading
import time
import unittest
import wsgiref.simple_server
from unittest import mock

from sportscli import app, hosteddb, replays, web, wsgi


SECRET = 'hosted-test-secret'
TOKEN = 'hostedtok'


def dns(host, port, *args, **kwargs):
    if host.lower().rstrip('.') != 'cdn.example':
        raise OSError(host)
    import socket
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port or 0))]


def call(handler, method, path, headers=None, body=b'', scheme='https'):
    path, _, query = path.partition('?')
    environ = {
        'REQUEST_METHOD': method,
        'PATH_INFO': path or '/',
        'QUERY_STRING': query,
        'SERVER_NAME': 'sports.example',
        'SERVER_PORT': '443',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'wsgi.version': (1, 0),
        'wsgi.url_scheme': scheme,
        'wsgi.input': io.BytesIO(body),
        'wsgi.errors': io.StringIO(),
        'wsgi.multithread': False,
        'wsgi.multiprocess': False,
        'wsgi.run_once': False,
        'REMOTE_ADDR': '203.0.113.9',
        'CONTENT_LENGTH': str(len(body)),
    }
    for name, value in (headers or {}).items():
        key = 'HTTP_' + name.upper().replace('-', '_')
        if name.lower() == 'content-type':
            environ['CONTENT_TYPE'] = value
        else:
            environ[key] = value
    captured = {}

    def start_response(status, response_headers, exc_info=None):
        captured['status'] = status
        captured['headers'] = response_headers

    chunks = handler(environ, start_response)
    return int(captured['status'].split()[0]), captured['headers'], b''.join(chunks)


class PageLayoutTests(unittest.TestCase):
    def test_cli_column_wrapped_leagues_and_keyboard_controls(self):
        self.assertIn('max-width:720px', web.PAGE)
        self.assertIn('.chips{display:flex;flex-wrap:wrap', web.PAGE)
        self.assertNotIn('scrollSelectedChip', web.PAGE)
        self.assertNotIn('font-size:22px', web.PAGE)
        self.assertIn('ArrowDown', web.PAGE)
        self.assertIn('keyCode === 461', web.PAGE)
        self.assertIn('keyCode === 10009', web.PAGE)
        self.assertIn('Tap play to continue.', web.PAGE)
        self.assertNotIn('var(--', web.PAGE, 'older TV browsers drop rules that use CSS variables')
        self.assertIn('outline:2px solid', web.PAGE)
        self.assertIn('prefers-reduced-motion:reduce', web.PAGE)

    def test_the_public_page_checks_in_batches_and_changes_source_by_itself(self):
        for part in ('api/check?', 'watchPlayback', '&recover=1', "'&skip='", 'maxBufferLength', 'data-hosted="0"'):
            self.assertIn(part, web.PAGE)


class TicketTests(unittest.TestCase):
    def test_ticket_round_trip_hides_the_upstream_url(self):
        server = web.Web.__new__(web.Web)
        server.token = 'secret'
        server.stateless = True
        server.proxy_secret = SECRET
        url = 'https://cdn.example/live/seg.ts?user=hidden'
        headers = {'Referer': 'https://player.example/watch'}
        downloaded = b'#EXTM3U\n#EXTINF:6,\nseg1.ts\n'
        with mock.patch.object(__import__('socket', fromlist=['getaddrinfo']), 'getaddrinfo', side_effect=dns), \
             mock.patch.object(web.relay, '_download', return_value=downloaded):
            import socket
            with mock.patch.object(socket, 'getaddrinfo', side_effect=dns):
                path = server.register(url, headers, '.m3u8')
                self.assertNotIn('cdn.example', path)
                self.assertNotIn('hidden', path)
                self.assertNotIn(SECRET, path)
                key = path.rsplit('/', 1)[-1].split('.')[0]
                body, kind = server.proxy(key)
                with mock.patch.object(web.time, 'time', return_value=time.time() + 60):
                    later, _kind = server.proxy(key)
        self.assertEqual(later, body, 'a refreshed playlist must list the same segments under the same addresses')
        self.assertEqual(kind, 'application/vnd.apple.mpegurl')
        self.assertNotIn(b'cdn.example', body)
        self.assertNotIn(b'hidden', body)
        self.assertIn(b'/secret/p/', body)
        self.assertTrue(body.strip().endswith(b'.ts'))

    def test_tampered_and_expired_tickets_fail(self):
        url, headers = 'https://cdn.example/a.ts', {'Referer': 'https://player.example/'}
        ticket = web.seal_proxy(url, headers, SECRET, int(time.time()) + 60)
        opened, saved, _expiry = web.open_proxy(ticket, SECRET, time.time())
        self.assertEqual(opened, url)
        self.assertEqual(saved, headers)
        flipped = ('A' if ticket[0] != 'A' else 'B') + ticket[1:]
        with self.assertRaises(ValueError):
            web.open_proxy(flipped, SECRET, time.time())
        expired = web.seal_proxy(url, headers, SECRET, int(time.time()) - 5)
        with self.assertRaises(ValueError):
            web.open_proxy(expired, SECRET, time.time())

    def test_stateless_playback_refuses_a_local_relay_url(self):
        page = web.Web({}, 'tok', stateless=True, proxy_secret=SECRET)
        self.addCleanup(page.close)
        feed = app.Feed('A', 'Main', url='https://cdn.example/live.m3u8', kind='direct')
        page.listings['g:nba:1'] = web.Listing([feed], live=True)
        with mock.patch.object(page.player, 'resolve_feed', return_value=('http://127.0.0.1:9/relay.m3u8', {})), \
             mock.patch.object(page.player, 'merge_backup') as merge:
            with self.assertRaises(RuntimeError):
                page.play({'league': 'nba', 'game': '1', 'i': '0'})
        merge.assert_not_called()


class HostedChoiceTests(unittest.TestCase):
    def test_watch_now_prefers_streams_that_work_from_every_server_address(self):
        page = web.Web({}, 'tok', stateless=True, proxy_secret=SECRET)
        self.addCleanup(page.close)
        found = web.Listing([app.Feed('Bite', 'FHD | 1080p', url='https://cdn.example/a', kind='candidate'),
                             app.Feed('PPV', 'SD', url='https://cdn.example/b', kind='ppv')])
        found.checks = {0: ('OK', 1080, 5), 1: ('OK', 540, 3)}
        self.assertEqual(page.auto_order(found), [0, 1])
        found.share()
        self.assertEqual(page.auto_order(found), [1, 0])
        self.assertEqual([row['i'] for row in found.rows()], [1, 0])


class PublicHostTests(unittest.TestCase):
    def setUp(self):
        hosteddb._MEMORY['games'] = {}
        hosteddb._MEMORY['replays'] = {}
        hosteddb._MEMORY['meta'] = {}
        self.store = hosteddb.Store()
        self.wsgi, self.page, _links = web.start(
            {'web_token': TOKEN}, host='127.0.0.1', port=0, directory=tempfile.mkdtemp(),
            behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
            public_host=True, store=self.store)
        self.addCleanup(self.page.close)

    def https(self, extra=None):
        headers = {'Host': 'sports.example', 'X-Forwarded-Proto': 'https'}
        if extra:
            headers.update(extra)
        return headers

    def test_root_serves_the_page_with_no_login(self):
        status, _headers, body = call(self.wsgi, 'GET', '/', self.https())
        self.assertEqual(status, 200)
        self.assertIn(b'Sports CLI', body)
        self.assertNotIn(b'Sign in', body)
        self.assertNotIn(b'Sign out', body)
        self.assertNotIn(b'password', body.lower())

    def test_root_with_query_does_not_redirect_loop(self):
        status, _headers, body = call(self.wsgi, 'GET', '/?ref=phone', self.https())
        self.assertEqual(status, 200)
        self.assertIn(b'Sports CLI', body)

    def test_vercel_config_preserves_request_paths_for_wsgi_entrypoint(self):
        root = os.path.dirname(os.path.dirname(__file__))
        with open(os.path.join(root, 'vercel.json')) as handle:
            config = json.load(handle)
        self.assertNotIn('rewrites', config)
        self.assertIn('sportscli/wsgi.py', config.get('functions', {}))

    def test_leagues_are_public(self):
        status, _headers, body = call(self.wsgi, 'GET', '/api/leagues', self.https())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[0]['id'], 'nba')

    def test_remote_screens_are_not_on_the_public_page(self):
        for path in ('/api/app/view', '/api/app/key?k=Enter', '/api/app/exit',
                     f'/{TOKEN}/api/app/view', f'/{TOKEN}/api/app/key?k=s'):
            status, _headers, body = call(self.wsgi, 'GET', path, self.https())
            self.assertEqual(status, 404, path)
            self.assertNotIn(b'Settings', body)
        names = {path for _method, path, _access, _kind in web.hosted_routes(TOKEN)}
        self.assertNotIn('/api/app/view', names)
        self.assertNotIn('/api/app/key', names)
        self.assertNotIn('/api/app/exit', names)
        with self.assertRaises(RuntimeError):
            self.page.screen()

    def test_token_path_still_works(self):
        status, _headers, body = call(self.wsgi, 'GET', f'/{TOKEN}/api/leagues', self.https())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[0]['id'], 'nba')

    def test_post_without_csrf_is_forbidden(self):
        status, _headers, body = call(self.wsgi, 'POST', '/api/play', self.https({
            'Origin': 'https://evil.example',
            'Sec-Fetch-Site': 'cross-site',
        }), b'x=1')
        self.assertEqual(status, 403)
        self.assertNotIn(b'nba', body)

    def test_same_origin_post_is_not_a_login(self):
        status, _headers, body = call(self.wsgi, 'POST', '/login', self.https({
            'Sec-Fetch-Site': 'same-origin',
            'Content-Type': 'application/x-www-form-urlencoded',
        }), b'password=nope')
        self.assertEqual(status, 404)

    def test_second_instance_sees_games_from_the_store(self):
        start = __import__('datetime').datetime.now(__import__('datetime').timezone.utc)
        game = app.Game('g1', 'A vs B', start, 'A', 'B', 'A', 'B', ['ESPN'], 'nba')
        self.page.remember_games('nba', [game])
        other, other_page, _links = web.start(
            {'web_token': TOKEN}, host='127.0.0.1', port=0, directory=tempfile.mkdtemp(),
            behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
            public_host=True, store=hosteddb.Store())
        self.addCleanup(other_page.close)
        found = other_page.find_game('nba', 'g1')
        self.assertIsNotNone(found)
        self.assertEqual(found.title, 'A vs B')

    def test_second_instance_sees_replays_from_the_store(self):
        replay = replays.ReplayGame(('nba', 'https://ex/r'), 'nba', 'A vs B', None,
                                    (replays.Replay('Site', 'A vs B', 'https://ex/r'),))
        self.page.remember_replay('rid1', replay)
        other, other_page, _links = web.start(
            {'web_token': TOKEN}, host='127.0.0.1', port=0, directory=tempfile.mkdtemp(),
            behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
            public_host=True, store=hosteddb.Store())
        self.addCleanup(other_page.close)
        found = other_page.find_replay('rid1')
        self.assertIsNotNone(found)
        self.assertEqual(found.title, 'A vs B')

    def test_stateless_sources_returns_pending_and_check_persists_across_instances(self):
        start = __import__('datetime').datetime.now(__import__('datetime').timezone.utc)
        game = app.Game('g-nba', 'Bulls at Heat', start, 'Heat', 'Bulls', 'Heat', 'Bulls', [], 'nba', state='live')
        self.page.remember_games('nba', [game])
        feeds = [
            app.Feed('NTV', 'Dead | 720p', url='https://cdn.example/dead.m3u8', kind='direct'),
            app.Feed('PPV', 'HD', 'home', url='https://cdn.example/embed/heat', kind='ppv'),
            app.Feed('Monster', 'Server 1 | 1080p', url='https://cdn.example/ok.m3u8', kind='direct'),
        ]

        def fake_probe(feed):
            if feed.kind == 'ppv':
                return {'height': 1080, 'speed': 3.5}
            if 'ok.m3u8' in feed.url:
                return {'height': 720, 'speed': 2.5}
            raise __import__('urllib.error', fromlist=['HTTPError']).HTTPError(feed.url, 403, 'Forbidden', None, None)

        with mock.patch.object(app, 'fetch_feeds', return_value=(feeds, [])), \
             mock.patch.object(app, 'quick_probe_feed', side_effect=fake_probe):
            status, _headers, body = call(self.wsgi, 'GET', '/api/sources?league=nba&game=g-nba', self.https())
            self.assertEqual(status, 200)
            initial = json.loads(body)
            # PPV is prioritized first for checking, and nothing is left stuck on Checking…
            self.assertEqual(initial['pending'], [1, 0, 2])
            self.assertFalse(any(row['checking'] for row in initial['sources']))

            status, _headers, body = call(
                self.wsgi, 'GET', '/api/check?league=nba&game=g-nba&indices=1,0,2', self.https())
            self.assertEqual(status, 200)
            checked = json.loads(body)
            self.assertEqual(checked['checked'], [1, 0, 2])
            self.assertEqual(checked['sources'][0]['i'], 1)
            self.assertTrue(checked['sources'][0]['ok'])
            self.assertEqual(checked['sources'][0]['quality'], '1080p')
            self.assertEqual(checked['sources'][-1]['i'], 0)
            self.assertTrue(checked['sources'][-1]['failed'])

            # Second stateless instance sees persisted check verdicts without re-checking.
            other, other_page, _links = web.start(
                {'web_token': TOKEN}, host='127.0.0.1', port=0, directory=tempfile.mkdtemp(),
                behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
                public_host=True, store=hosteddb.Store())
            self.addCleanup(other_page.close)
            status, _headers, body = call(other, 'GET', '/api/sources?league=nba&game=g-nba', self.https())
            self.assertEqual(status, 200)
            second = json.loads(body)
            self.assertEqual(second['pending'], [])
            self.assertEqual(second['sources'][0]['i'], 1)
            self.assertTrue(second['sources'][0]['ok'])
            self.assertTrue(second['sources'][-1]['failed'])

        # Persisted check cache must never contain raw URLs.
        stored = hosteddb._MEMORY['meta'].get('source_checks', '')
        self.assertNotIn('cdn.example', stored)
        self.assertNotIn('heat', stored)

    def test_proxy_falls_back_to_chrome_tls_on_403(self):
        import socket
        import urllib.error
        url = 'https://cdn.example/live/index.m3u8'
        headers = {'Referer': 'https://ntv.example/watch'}
        playlist = b'#EXTM3U\n#EXTINF:4,\nseg.ts\n'
        with mock.patch.object(socket, 'getaddrinfo', side_effect=dns), \
             mock.patch.object(web.relay, '_download', side_effect=urllib.error.HTTPError(url, 403, 'Forbidden', None, None)), \
             mock.patch.object(web.ppv, 'available', return_value=True), \
             mock.patch.object(web.ppv, 'fetch', return_value=playlist) as cffi_fetch:
            path = self.page.register(url, headers, '.m3u8')
            key = path.rsplit('/', 1)[-1].split('.')[0]
            body, kind = self.page.proxy(key)
        cffi_fetch.assert_called_once()
        self.assertEqual(kind, 'application/vnd.apple.mpegurl')
        self.assertIn(b'/p/', body)

    def test_fetch_feeds_returns_fast_providers_when_one_hangs(self):
        start = __import__('datetime').datetime.now(__import__('datetime').timezone.utc)
        game = app.Game('g-fast', 'A at B', start, 'B', 'A', 'B', 'A', [], 'nba', state='live')
        fast = app.Feed('PPV', 'HD', 'home', url='https://cdn.example/embed/a', kind='ppv')

        def slow():
            time.sleep(0.6)
            return [app.Feed('Slow', 'S', url='https://cdn.example/slow', kind='direct')]

        with mock.patch.object(app, 'feed_tasks', return_value=[('Fast', lambda: [fast]), ('Slow', slow)]):
            feeds, errors = app.fetch_feeds(game, {}, timeout=0.15)
        self.assertEqual([f.source for f in feeds], ['PPV'])
        self.assertIn('Slow: TimeoutError', errors)

    def test_quick_probe_feed_checks_ppv_when_cffi_available(self):
        feed = app.Feed('PPV', 'HD', 'home', url='https://cdn.example/embed/heat', kind='ppv')
        with mock.patch.object(app.ppv, 'available', return_value=True), \
             mock.patch.object(app.ppv, 'resolve_embed', return_value=('https://cdn.example/index.m3u8', {'Referer': 'https://cdn.example/embed/heat'})) as resolve, \
             mock.patch.object(app.grading, 'inspect_stream', return_value={'latency_ms': 120, 'height': 1080, 'speed': 3.2}) as inspect:
            result = app.quick_probe_feed(feed)
        resolve.assert_called_once()
        inspect.assert_called_once()
        self.assertEqual(result['height'], 1080)


class CsrfTests(unittest.TestCase):
    def test_sec_fetch_site_same_origin_passes(self):
        self.assertTrue(web.csrf_ok({'Sec-Fetch-Site': 'same-origin'}))
        self.assertTrue(web.csrf_ok({'Sec-Fetch-Site': 'none'}))
        self.assertFalse(web.csrf_ok({'Sec-Fetch-Site': 'cross-site'}))
        self.assertFalse(web.csrf_ok({'Origin': 'null'}))
        self.assertFalse(web.csrf_ok({}))
        self.assertTrue(web.csrf_ok({'Origin': 'https://sports.example'}))


class WsgiEntryTests(unittest.TestCase):
    def test_configured_entry_serves_without_a_password(self):
        wsgi._app = None
        env = {'SPORTS_WEB_TOKEN': TOKEN, 'SPORTS_WEB_SECRET': SECRET}
        with mock.patch.dict(os.environ, env, clear=False):
            wsgi._app = None
            status, _headers, body = call(wsgi.app, 'GET', '/', {
                'Host': 'sports.example', 'X-Forwarded-Proto': 'https',
            })
        self.assertEqual(status, 200)
        self.assertIn(b'Sports CLI', body)
        self.assertNotIn(b'Sign in', body)
        self.assertNotIn(SECRET.encode(), body)
        wsgi._app.web.close()
        wsgi._app = None

    def test_wsgiref_serves_the_page_and_a_league_route(self):
        handler, page, _links = web.start(
            {'web_token': TOKEN}, host='127.0.0.1', directory=tempfile.mkdtemp(),
            behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
            public_host=True, store=hosteddb.Store())
        self.addCleanup(page.close)
        httpd = wsgiref.simple_server.make_server('127.0.0.1', 0, handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        import http.client
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        connection.request('GET', '/', headers={'Host': 'sports.example', 'X-Forwarded-Proto': 'https'})
        response = connection.getresponse()
        page_body = response.read()
        self.assertEqual(response.status, 200)
        self.assertIn(b'Sports CLI', page_body)
        connection.request(
            'GET', '/api/leagues',
            headers={'Host': 'sports.example', 'X-Forwarded-Proto': 'https'})
        leagues = connection.getresponse()
        payload = leagues.read()
        connection.close()
        self.assertEqual(leagues.status, 200)
        self.assertEqual(json.loads(payload)[0]['id'], 'nba')

    def test_published_page_boots_without_database_url_or_secret(self):
        hosteddb.reset()
        wsgi._app = None
        env = {'CURSOR_APP_ID': 'app-1', 'DATABASE_URL': '', 'SPORTS_WEB_SECRET': '',
               'SPORTS_WEB_TOKEN': TOKEN}
        try:
            with mock.patch.dict(os.environ, env, clear=False):
                status, _headers, body = call(wsgi.app, 'GET', '/', {
                    'Host': 'sports.example', 'X-Forwarded-Proto': 'https',
                })
            self.assertEqual(status, 200)
            self.assertIn(b'Sports CLI', body)
            self.assertNotIn(b'not configured', body)
        finally:
            if wsgi._app is not None:
                wsgi._app.web.close()
            wsgi._app = None
            hosteddb.reset()

    def test_missing_psycopg_still_serves_when_database_url_is_set(self):
        hosteddb.reset()
        hosteddb._PSYCOPG = None
        wsgi._app = None
        env = {'CURSOR_APP_ID': 'app-1', 'DATABASE_URL': 'postgres://sports.example/db',
               'SPORTS_WEB_SECRET': '', 'SPORTS_WEB_TOKEN': TOKEN}
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(hosteddb.subprocess, 'run', side_effect=OSError('no pip')) as install:
                status, _headers, body = call(wsgi.app, 'GET', '/', {
                    'Host': 'sports.example', 'X-Forwarded-Proto': 'https',
                })
            self.assertEqual(status, 200)
            self.assertIn(b'Sports CLI', body)
            install.assert_called()
            args = install.call_args[0][0]
            self.assertIn('pip', args)
            self.assertTrue(any('psycopg' in str(part) for part in args))
        finally:
            if wsgi._app is not None:
                wsgi._app.web.close()
            wsgi._app = None
            hosteddb.reset()

    def test_ticket_secret_is_minted_and_reused_without_env(self):
        hosteddb.reset()
        hosteddb._MEMORY['meta'] = {}
        first = hosteddb.proxy_secret()
        second = hosteddb.proxy_secret()
        self.assertGreaterEqual(len(first), 16)
        self.assertEqual(first, second)
        hosteddb.reset()

    def test_ticket_secret_is_stored_in_postgres_when_connected(self):
        class Conn:
            def __init__(self):
                self.meta = {}
                self.rows = []

            def execute(self, sql, params=None):
                text = ' '.join(sql.split()).lower()
                if 'select value from sports_meta' in text:
                    value = self.meta.get('proxy_secret')
                    self.rows = [(value,)] if value else []
                elif 'insert into sports_meta' in text:
                    self.meta.setdefault('proxy_secret', params[0])
                    self.rows = []
                else:
                    self.rows = []
                return self

            def fetchone(self):
                return self.rows[0] if self.rows else None

        hosteddb.reset()
        conn = Conn()
        with mock.patch.object(hosteddb, '_pool', return_value=conn):
            first = hosteddb.proxy_secret()
            second = hosteddb.proxy_secret()
        self.assertGreaterEqual(len(first), 16)
        self.assertEqual(first, second)
        self.assertEqual(conn.meta['proxy_secret'], first)
        hosteddb.reset()

    def test_closed_postgres_connection_reconnects_for_games(self):
        class DeadConn:
            def execute(self, sql, params=None):
                raise RuntimeError('the connection is closed')

            def close(self):
                pass

        class LiveConn:
            def __init__(self):
                self.games = {}
                self.rows = []

            def execute(self, sql, params=None):
                text = ' '.join(sql.split()).lower()
                if 'insert into sports_games' in text:
                    self.games[(params[0], params[1])] = json.loads(params[2])
                    self.rows = []
                elif 'select payload from sports_games' in text:
                    payload = self.games.get((params[0], params[1]))
                    self.rows = [(payload,)] if payload else []
                else:
                    self.rows = []
                return self

            def fetchone(self):
                return self.rows[0] if self.rows else None

        hosteddb.reset()
        live = LiveConn()
        conns = iter([DeadConn(), live, live])
        start = __import__('datetime').datetime.now(__import__('datetime').timezone.utc)
        game = app.Game('g9', 'Lakers vs Celtics', start, 'Lakers', 'Celtics', 'Lakers', 'Celtics', ['ESPN'], 'nba')
        with mock.patch.object(hosteddb, '_pool', side_effect=lambda: next(conns)):
            store = hosteddb.Store()
            store.put_game('nba', game)
            loaded = store.get_game('nba', 'g9')
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.title, 'Lakers vs Celtics')
        hosteddb.reset()

    def test_unreachable_postgres_falls_back_to_memory_without_error(self):
        class DeadConn:
            def execute(self, sql, params=None):
                raise RuntimeError('the connection is closed')

            def close(self):
                pass

        hosteddb.reset()
        hosteddb._MEMORY['games'] = {}
        start = __import__('datetime').datetime.now(__import__('datetime').timezone.utc)
        game = app.Game('g10', 'Knicks vs Heat', start, 'Knicks', 'Heat', 'Knicks', 'Heat', ['TNT'], 'nba')
        with mock.patch.object(hosteddb, '_pool', side_effect=lambda: DeadConn()):
            store = hosteddb.Store()
            store.put_game('nba', game)
            loaded = store.get_game('nba', 'g10')
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.title, 'Knicks vs Heat')
        hosteddb.reset()


if __name__ == '__main__':
    unittest.main()
