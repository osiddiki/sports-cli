import http.client
import json
import pathlib
import socket
import tempfile
import threading
import unittest
from collections import OrderedDict
from unittest import mock

from sportscli import app, web, webauth

PASSWORD = 'synthetic test passphrase'
PROBES = ('GET', 'POST', 'HEAD', 'PUT')

ROUTES_AT_12193f9 = (
    ('GET', '/', 'public', 'exact'),
    ('GET', '/login', 'public', 'exact'),
    ('POST', '/login', 'public', 'exact'),
    ('POST', '/logout', 'session', 'exact'),
    ('GET', '/{token}', 'session', 'exact'),
    ('GET', '/{token}/', 'session', 'exact'),
    ('GET', '/{token}/index.html', 'session', 'exact'),
    ('GET', '/{token}/manifest.json', 'session', 'exact'),
    ('GET', '/{token}/p/x', 'session', 'exact'),
    ('GET', '/{token}/api/leagues', 'session', 'exact'),
    ('GET', '/{token}/api/games', 'session', 'exact'),
    ('GET', '/{token}/api/channels', 'session', 'exact'),
    ('GET', '/{token}/api/sources', 'session', 'exact'),
    ('GET', '/{token}/api/play', 'session', 'exact'),
    ('GET', '/{token}/api/app/view', 'session', 'exact'),
    ('GET', '/{token}/api/app/key', 'session', 'exact'),
    ('GET', '/{token}/api/app/exit', 'session', 'exact'),
)


def routes_for(token):
    table = getattr(web, 'password_routes', None)
    if table is None:
        return [tuple(part.replace('{token}', token) if isinstance(part, str) else part for part in row) for row in ROUTES_AT_12193f9]
    return table(token)


class PasswordGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config = pathlib.Path(self.directory.name) / 'config.json'
        patcher = mock.patch.object(app, 'CONFIG', config)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(app, 'save_config')
        patcher.start()
        self.addCleanup(patcher.stop)
        webauth.set_password(self.directory.name, PASSWORD)
        # The home-network listener for TV links binds the LAN address; here that is loopback.
        patcher = mock.patch.object(web, 'lan_address', return_value='127.0.0.1')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server, self.web, _links = web.start({'web_token': 'tok'}, host='127.0.0.1', port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), self.web.close()))
        self.port = self.server.server_address[1]

    def fetch(self, method, path, proto):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {}
        if proto is not None:
            headers['X-Forwarded-Proto'] = proto
        body = b'' if method == 'POST' else None
        if method == 'POST':
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            headers['Origin'] = f'https://127.0.0.1:{self.port}'
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        response.read()
        status = response.status
        connection.close()
        return status

    def test_route_table_declares_each_path_once(self):
        table = getattr(web, 'password_routes', None)
        if table is None:
            self.skipTest('this tree has no password_routes table')
        rows = table('tok')
        self.assertEqual(len(rows), len({(method, path) for method, path, _access, _kind in rows}))
        for _method, _path, access, kind in rows:
            self.assertIn(access, (web.PUBLIC, web.SESSION, getattr(web, 'STREAM', web.SESSION)))
            self.assertIn(kind, ('exact', 'prefix'))

    def declared_access(self, rows, probe, path):
        access = None
        probe = 'GET' if probe == 'HEAD' else probe  # HEAD is a GET without the body, under the same rule
        for method, route_path, route_access, kind in rows:
            if probe != method:
                continue
            if kind == 'exact' and path == route_path:
                access = route_access
            elif kind == 'prefix' and path.startswith(route_path):
                access = route_access
        return access

    def test_every_route_and_method_refuses_plain_http_and_a_missing_session(self):
        rows = routes_for('tok')
        targets = []
        for _method, path, _access, kind in rows:
            targets.append(path)
            if kind == 'prefix':
                targets.append(path + 'item')
        violations = []
        seen = set()
        for path in targets:
            for probe in PROBES:
                if (probe, path) in seen:
                    continue
                seen.add((probe, path))
                access = self.declared_access(rows, probe, path)
                for proto, label in ((None, 'no X-Forwarded-Proto'), ('http', 'X-Forwarded-Proto: http')):
                    status = self.fetch(probe, path, proto)
                    if status != 400:
                        violations.append(f'{probe} {path} {label} -> {status}, want 400')
                if access != 'public':
                    status = self.fetch(probe, path, 'https')
                    if 200 <= status < 300:
                        violations.append(f'{probe} {path} https without a session -> {status}')
        self.assertEqual(violations, [])
        self.assertEqual(self.fetch('GET', '/', 'https'), 200)
        if getattr(web, 'password_routes', None) is not None:
            self.assertEqual(self.fetch('GET', '/favicon.ico', 'https'), 204)
            self.assertEqual(self.fetch('GET', '/login', 'https'), 200)

    def get(self, path, method='GET', with_headers=False):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        connection.request(method, path, headers={'X-Forwarded-Proto': 'https'})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return (response.status, body, response) if with_headers else (response.status, body)

    def test_a_tv_link_reaches_its_own_stream_without_a_session_and_nothing_else(self):
        # An AirPlay receiver fetches the stream itself and has no session cookie.
        sources = {'https://cdn.example/live/index.m3u8': b'#EXTM3U\n#EXTINF:2,\nseg1.ts\n',
                   'https://cdn.example/live/seg1.ts': b'\x47' * 188,
                   'https://cdn.example/other/index.m3u8': b'#EXTM3U\n#EXTINF:2,\nseg9.ts\n'}
        def download(url, *args, **kwargs): return sources[url]
        with mock.patch.object(web.providers, 'public_url', return_value=True), \
                mock.patch.object(web.relay, '_download', side_effect=download):
            mine = self.web.register('https://cdn.example/live/index.m3u8', {}, '.m3u8')
            other = self.web.register('https://cdn.example/other/index.m3u8', {}, '.m3u8')
            tv = self.web.with_tv_url({'url': mine})['tv_url']
            self.assertTrue(tv.startswith('/tok/tv/'))
            status, body = self.get(tv)
            self.assertEqual(status, 200)
            segment = next(line for line in body.decode().splitlines() if line and not line.startswith('#'))
            self.assertTrue(segment.startswith(tv.rsplit('/', 1)[0] + '/'), 'segments stay under the same link')
            self.assertEqual(self.get(segment), (200, b'\x47' * 188))
            link = tv.split('/')[3]
            self.assertEqual(self.get(f'/tok/tv/{link}/{other.rsplit("/", 1)[1]}')[0], 404, 'another stream')
            self.assertEqual(self.get('/tok/tv/forged/' + mine.rsplit('/', 1)[1])[0], 404, 'a made-up link')
            self.assertNotEqual(self.get(mine)[0], 200, 'the session path still needs a session')
            self.web.tv_links[link]['used'] -= web.TV_LINK_IDLE + 1
            self.assertEqual(self.get(tv)[0], 404, 'an idle link expires')

    def test_a_tv_link_reaches_its_own_episode_file_and_subtitles_and_nothing_else(self):
        # A show kept on disk is played straight from the media folder; AirPlay needs it without a session.
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            (root / 'show e01.mp4').write_bytes(b'episode one')
            (root / 'show e01.en.vtt').write_bytes(b'WEBVTT')
            (root / 'show e02.mp4').write_bytes(b'episode two')
            with mock.patch.object(web.shows, 'root', return_value=root):
                tv = self.web.with_tv_url({'url': '/tok/media/show%20e01.mp4',
                                           'subtitles': '/tok/media/show%20e01.en.vtt'})['tv_url']
                link = tv.split('/')[3]
                self.assertEqual(tv, f'/tok/tv/{link}/media/show%20e01.mp4')
                self.assertEqual(self.get(tv), (200, b'episode one'))
                status, body, response = self.get(tv, 'HEAD', with_headers=True)
                self.assertEqual((status, body, response.getheader('Content-Length')), (200, b'', '11'), 'HEAD gives headers only')
                self.assertEqual(self.get(f'/tok/tv/{link}/media/show%20e01.en.vtt'), (200, b'WEBVTT'))
                self.assertEqual(self.get(f'/tok/tv/{link}/media/show%20e02.mp4')[0], 404, 'another episode')
                self.assertEqual(self.get('/tok/tv/forged/media/show%20e01.mp4')[0], 404, 'a made-up link')
                self.assertNotEqual(self.get('/tok/media/show%20e01.mp4')[0], 200, 'the session path still needs a session')
                # A server restart (the nightly one, an update) keeps the episode playing on the TV.
                saved = self.web.tv_links_file()
                self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
                restarted = web.Web.__new__(web.Web)
                restarted.lock, restarted.tv_links, restarted.tv_links_on = threading.Lock(), OrderedDict(), True
                self.assertEqual(restarted.restore_tv_links(), 1)
                self.assertEqual(restarted.tv_media(f'{link}/media/show%20e01.mp4'), 'show e01.mp4')
                with self.assertRaises(LookupError): restarted.tv_media(f'{link}/media/show%20e02.mp4')
                entry = json.loads(saved.read_text())
                entry[link]['made'] -= web.TV_LINK_LIFETIME
                saved.write_text(json.dumps(entry))
                expired = web.Web.__new__(web.Web)
                expired.lock, expired.tv_links, expired.tv_links_on = threading.Lock(), OrderedDict(), True
                self.assertEqual(expired.restore_tv_links(), 0, 'a link past its lifetime stays gone')
                self.web.tv_links[link]['used'] -= web.TV_LINK_IDLE + 1
                self.assertEqual(self.get(tv)[0], 404, 'an idle link expires')

    def test_the_home_network_port_serves_tv_links_and_nothing_else(self):
        # A screen in the house fetches its TV link here; no page, API, session or form is reachable.
        origin = self.web.tv_lan_origin
        self.assertTrue(origin and origin.startswith('http://127.0.0.1:'))
        lan_port = int(origin.rsplit(':', 1)[1])
        def lan(method, path):
            connection = http.client.HTTPConnection('127.0.0.1', lan_port, timeout=10)
            connection.request(method, path, body=b'' if method == 'POST' else None,
                               headers={'X-Forwarded-Proto': 'https'})
            response = connection.getresponse()
            body = response.read()
            connection.close()
            return response.status, body
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            (root / 'show e01.mp4').write_bytes(b'episode one')
            with mock.patch.object(web.shows, 'root', return_value=root):
                url = self.web.screen_url('/tok/media/show%20e01.mp4')
                self.assertTrue(url.startswith(origin + '/tok/tv/'), url)
                self.assertEqual(lan('GET', url[len(origin):]), (200, b'episode one'))
                self.assertEqual(lan('HEAD', url[len(origin):])[0], 200)
                for method, path in [('GET', '/'), ('GET', '/login'), ('POST', '/login'), ('GET', '/tok/'),
                                     ('GET', '/tok/api/channels'), ('GET', '/tok/media/show%20e01.mp4'),
                                     ('GET', '/tok/p/x.m3u8'), ('POST', url[len(origin):]),
                                     ('GET', '/tok/tv/forged/media/show%20e01.mp4')]:
                    self.assertEqual(lan(method, path)[0], 404, f'{method} {path}')

    def test_a_refused_post_does_not_run_its_body_as_the_next_request(self):
        smuggled = (
            f'GET /tok/ HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
            f'X-Forwarded-Proto: https\r\n\r\n'
        ).encode()
        head = (
            f'POST /logout HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
            f'X-Forwarded-Proto: https\r\nOrigin: https://127.0.0.1:{self.port}\r\n'
            f'Content-Type: application/x-www-form-urlencoded\r\n'
            f'Content-Length: {len(smuggled)}\r\nConnection: keep-alive\r\n\r\n'
        ).encode()
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as raw:
            raw.sendall(head + smuggled)
            raw.settimeout(2)
            data = b''
            while True:
                try:
                    chunk = raw.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
        self.assertTrue(data.startswith(b'HTTP/1.1 403'), data.split(b'\r\n', 1)[0])
        self.assertEqual(data.count(b'HTTP/1.1 '), 1)
        self.assertNotIn(b'303', data)
        self.assertIn(b'Connection: close', data)
