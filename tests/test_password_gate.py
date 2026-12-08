import http.client
import pathlib
import socket
import tempfile
import threading
import unittest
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
            self.assertIn(access, (web.PUBLIC, web.SESSION))
            self.assertIn(kind, ('exact', 'prefix'))

    def declared_access(self, rows, probe, path):
        access = None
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
