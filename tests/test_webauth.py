import http.client
import json
import os
import pathlib
import stat
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

from sportscli import app, web, webauth

PASSWORD = 'synthetic test passphrase'
HTTPS = {'X-Forwarded-Proto': 'https'}


class Clock:
    def __init__(self): self.now = 1_000_000.0
    def __call__(self): return self.now


class HashTests(unittest.TestCase):
    def test_round_trip_and_wrong_password(self):
        stored = webauth.hash_password(PASSWORD)
        self.assertTrue(stored.startswith('scrypt$'))
        self.assertNotIn(PASSWORD, stored)
        self.assertTrue(webauth.verify_password(PASSWORD, stored))
        self.assertFalse(webauth.verify_password(PASSWORD + 'x', stored))
        self.assertFalse(webauth.verify_password(PASSWORD, 'garbage'))
        self.assertNotEqual(stored, webauth.hash_password(PASSWORD))

    def test_set_password_is_private_and_stores_only_a_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            webauth.set_password(directory, PASSWORD)
            path = pathlib.Path(directory) / webauth.PASSWORD_FILE
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn(PASSWORD, path.read_text())
            with self.assertRaises(ValueError): webauth.set_password(directory, 'short')

    def test_cli_reads_one_line_from_stdin(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch('sys.stdin') as stdin:
            stdin.isatty.return_value = False; stdin.readline.return_value = PASSWORD + '\n'
            with mock.patch('builtins.print') as shown:
                self.assertEqual(webauth.cli_set_password(directory), 0)
            self.assertNotIn(PASSWORD, repr(shown.call_args_list))
            self.assertTrue(webauth.Auth(directory).enabled)
            stdin.readline.return_value = 'tiny\n'
            with mock.patch('builtins.print'): self.assertEqual(webauth.cli_set_password(directory), 2)


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        webauth.set_password(self.directory.name, PASSWORD)
        self.clock = Clock(); self.auth = webauth.Auth(self.directory.name, self.clock)

    def test_lockout_grows_and_a_good_password_is_refused_while_locked(self):
        for _ in range(webauth.CLIENT_FREE_FAILURES): self.assertEqual(self.auth.attempt('1.2.3.4', 'nope')[0], 'bad')
        verdict, wait = self.auth.attempt('1.2.3.4', PASSWORD)
        self.assertEqual(verdict, 'locked'); self.assertLessEqual(wait, 61)
        self.assertEqual(self.auth.attempt('5.6.7.8', PASSWORD)[0], 'ok')
        self.clock.now += 61
        self.assertEqual(self.auth.attempt('1.2.3.4', 'nope')[0], 'bad')

    def test_second_lockout_is_longer(self):
        for _ in range(5): self.auth.attempt('a', 'x')
        self.clock.now += 61
        self.auth.attempt('a', 'x')
        verdict, wait = self.auth.attempt('a', PASSWORD)
        self.assertEqual(verdict, 'locked'); self.assertGreater(wait, 200)

    def test_many_clients_failing_locks_everyone(self):
        for number in range(webauth.GLOBAL_LIMIT): self.auth.attempt(f'10.0.0.{number}', 'x')
        self.assertEqual(self.auth.attempt('9.9.9.9', PASSWORD)[0], 'locked')
        self.clock.now += webauth.GLOBAL_LOCK + 1
        self.assertEqual(self.auth.attempt('9.9.9.9', PASSWORD)[0], 'ok')

    def test_lockout_and_sessions_survive_a_restart_without_storing_the_id(self):
        session = self.auth.new_session()
        for _ in range(5): self.auth.attempt('a', 'x')
        again = webauth.Auth(self.directory.name, self.clock)
        self.assertTrue(again.check_session(session)[0])
        self.assertEqual(again.attempt('a', PASSWORD)[0], 'locked')
        text = (pathlib.Path(self.directory.name) / webauth.STATE_FILE).read_text()
        self.assertNotIn(session, text); self.assertNotIn(PASSWORD, text)
        self.assertEqual(stat.S_IMODE((pathlib.Path(self.directory.name) / webauth.STATE_FILE).stat().st_mode), 0o600)

    def test_sessions_expire_slide_and_are_capped(self):
        session = self.auth.new_session()
        self.clock.now += webauth.REFRESH_AFTER + 1
        self.assertEqual(self.auth.check_session(session), (True, True))
        self.clock.now += webauth.SESSION_SECONDS - 10
        self.assertTrue(self.auth.check_session(session)[0])
        self.clock.now += webauth.SESSION_SECONDS + 10
        self.assertFalse(self.auth.check_session(session)[0])
        self.assertFalse(self.auth.check_session('')[0]); self.assertFalse(self.auth.check_session('x' * 500)[0])
        for _ in range(webauth.MAX_SESSIONS + 5): last = self.auth.new_session()
        self.assertEqual(len(self.auth.sessions), webauth.MAX_SESSIONS)
        self.assertTrue(self.auth.check_session(last)[0])

    def test_changing_the_password_signs_a_running_server_out(self):
        session = self.auth.new_session()
        self.assertEqual(self.auth.attempt('a', 'x')[0], 'bad')
        webauth.set_password(self.directory.name, PASSWORD + '2')
        self.assertFalse(self.auth.check_session(session)[0])
        self.assertEqual(self.auth.attempt('a', PASSWORD)[0], 'bad')
        self.assertEqual(self.auth.attempt('b', PASSWORD + '2')[0], 'ok')
        self.assertFalse(self.auth.check_session(session)[0])

    def test_a_password_rotated_during_the_check_issues_no_session_and_no_failure(self):
        def rotate(password, stored):
            webauth.set_password(self.directory.name, PASSWORD + '3'); return True
        with mock.patch.object(webauth, 'verify_password', rotate):
            self.assertEqual(self.auth.attempt('a', PASSWORD), ('bad', 0))
        self.assertFalse(self.auth.sessions); self.assertFalse(self.auth.failures)

    def test_a_good_attempt_returns_a_live_session(self):
        verdict, session = self.auth.attempt('a', PASSWORD)
        self.assertEqual(verdict, 'ok'); self.assertTrue(self.auth.check_session(session)[0])

    def test_bad_numbers_in_the_state_file_are_discarded(self):
        path = pathlib.Path(self.directory.name) / webauth.STATE_FILE
        for state in ({'locked_until': 1e999}, {'locked_until': 10 ** 400}, {'failures': {'a': [1.5, 0, 0]}}, {'failures': {'a': [True, 0, 0]}}):
            path.write_text(json.dumps({'generation': self.auth.generation, **state}).replace('Infinity', '1e999'))
            again = webauth.Auth(self.directory.name, self.clock)
            self.assertEqual(again.attempt('a', PASSWORD)[0], 'ok')

    def test_a_burst_cannot_slip_past_the_limits(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            verdicts = [v for v, _ in pool.map(lambda _: self.auth.attempt('burst', 'x'), range(12))]
        self.assertLessEqual(verdicts.count('bad'), webauth.MAX_WAITING)
        self.assertGreaterEqual(verdicts.count('locked'), 12 - webauth.MAX_WAITING - 1)

    def test_ipv6_addresses_share_a_client_slot(self):
        for number in range(5): self.auth.attempt(f'2001:db8:1:2::{number:x}', 'x')
        self.assertEqual(self.auth.attempt('2001:db8:1:2:ffff::1', PASSWORD)[0], 'locked')

    def test_a_broken_state_file_does_not_stop_startup(self):
        (pathlib.Path(self.directory.name) / webauth.STATE_FILE).write_text('[1, 2]')
        self.assertFalse(webauth.Auth(self.directory.name, self.clock).sessions)

    def test_changing_the_password_signs_everyone_out(self):
        session = self.auth.new_session()
        webauth.set_password(self.directory.name, PASSWORD + '2')
        self.assertFalse(webauth.Auth(self.directory.name, self.clock).check_session(session)[0])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        patcher = mock.patch.object(app, 'CONFIG', pathlib.Path(self.directory.name) / 'config.json'); patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(app, 'save_config'); patcher.start(); self.addCleanup(patcher.stop)
        webauth.set_password(self.directory.name, PASSWORD)
        self.server, self.web, _ = web.start({'web_token': 'tok'}, host='127.0.0.1', port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), self.web.close()))
        self.port = self.server.server_address[1]

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {'X-Forwarded-Proto': 'https', **(headers or {})}
        if method == 'POST': headers.setdefault('Origin', f'https://127.0.0.1:{self.port}')
        headers = {k: v for k, v in headers.items() if v is not None}
        if body is not None: headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse(); data = response.read(); connection.close()
        return response, data

    @staticmethod
    def cookies(response):
        return {c.split('=', 1)[0]: c for c in response.headers.get_all('Set-Cookie') or []}

    def login_form(self):
        response, data = self.request('GET', '/')
        self.assertEqual(response.status, 200)
        csrf = self.cookies(response)[webauth.CSRF_COOKIE].split(';')[0].split('=', 1)[1]
        self.assertIn(csrf.encode(), data)
        return csrf

    def post_login(self, password, csrf=None, headers=None, send_cookie=True):
        csrf = csrf or self.login_form()
        sent = {}
        if send_cookie: sent['Cookie'] = f'{webauth.CSRF_COOKIE}={csrf}'
        sent.update(headers or {})
        return self.request('POST', '/login', urllib.parse.urlencode({'password': password, 'csrf': csrf}), sent)

    def sign_in(self):
        response, _ = self.post_login(PASSWORD)
        self.assertEqual(response.status, 303); self.assertEqual(response.headers['Location'], '/tok/')
        return self.cookies(response)[webauth.SESSION_COOKIE].split(';')[0]

    def test_everything_needs_a_session(self):
        for path in ('/tok/', '/tok/api/leagues', '/tok/p/x', '/other/', '/login/..'):
            response, data = self.request('GET', path)
            self.assertEqual(response.status, 303, path); self.assertEqual(response.headers['Location'], '/login')
            self.assertNotIn(b'Sports', data)
        self.assertEqual(self.request('POST', '/tok/api/play', headers=HTTPS)[0].status, 404)

    def test_login_sets_a_hardened_cookie_and_opens_the_page(self):
        cookie = self.sign_in()
        response, _ = self.post_login(PASSWORD)
        header = self.cookies(response)[webauth.SESSION_COOKIE]
        for part in ('Path=/', 'Secure', 'HttpOnly', 'SameSite=Strict', f'Max-Age={webauth.SESSION_SECONDS}'):
            self.assertIn(part, header)
        self.assertNotIn('Domain', header); self.assertTrue(header.startswith('__Host-'))
        page, data = self.request('GET', '/tok/', headers={'Cookie': cookie})
        self.assertEqual(page.status, 200); self.assertIn(b'action="/logout"', data)
        self.assertEqual(page.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(self.request('GET', '/', headers={'Cookie': cookie})[0].headers['Location'], '/tok/')
        with mock.patch.object(self.web, 'leagues', return_value=[]):
            self.assertEqual(self.request('GET', '/tok/api/leagues', headers={'Cookie': cookie})[0].status, 200)

    def test_wrong_password_and_missing_csrf(self):
        response, _ = self.post_login('wrong')
        self.assertEqual(response.status, 401); self.assertNotIn(webauth.SESSION_COOKIE, self.cookies(response))
        response, _ = self.post_login(PASSWORD, send_cookie=False)
        self.assertEqual(response.status, 403)
        response, _ = self.post_login(PASSWORD, csrf='made-up', headers={'Cookie': f'{webauth.CSRF_COOKIE}=other'})
        self.assertEqual(response.status, 403)

    def test_lockout_over_http_uses_the_forwarded_client_only_from_the_proxy(self):
        for _ in range(webauth.CLIENT_FREE_FAILURES): self.post_login('wrong', headers={'X-Forwarded-For': '203.0.113.7'})
        response, _ = self.post_login(PASSWORD, headers={'X-Forwarded-For': '203.0.113.7'})
        self.assertEqual(response.status, 429); self.assertIn('Retry-After', response.headers)
        response, _ = self.post_login(PASSWORD, headers={'X-Forwarded-For': '203.0.113.8'})
        self.assertEqual(response.status, 303)

    def test_a_visitor_cannot_dodge_the_lockout_with_made_up_addresses(self):
        def claims(n, seen='203.0.113.7'):
            return {'CF-Connecting-IP': f'198.51.100.{n}', 'X-Forwarded-For': f'198.51.100.{n}, {seen}'}
        for n in range(webauth.CLIENT_FREE_FAILURES): self.post_login('wrong', headers=claims(n))
        self.assertEqual(self.post_login(PASSWORD, headers=claims(99))[0].status, 429)
        self.assertEqual(self.post_login(PASSWORD, headers=claims(99, '203.0.113.8'))[0].status, 303)

    def test_cross_origin_and_plain_http_posts_are_refused(self):
        self.assertEqual(self.post_login(PASSWORD, headers={'Origin': 'https://evil.example'})[0].status, 403)
        self.assertEqual(self.post_login(PASSWORD, headers={'X-Forwarded-Proto': 'http'})[0].status, 400)
        self.assertEqual(self.post_login(PASSWORD, headers={'X-Forwarded-Proto': None})[0].status, 400)
        self.assertEqual(self.post_login(PASSWORD, headers={'Origin': None})[0].status, 403)
        self.assertEqual(self.post_login(PASSWORD, headers={'Origin': f'http://127.0.0.1:{self.port}'})[0].status, 403)
        self.assertEqual(self.post_login(PASSWORD, headers={'Origin': f'https://127.0.0.1:{self.port}'})[0].status, 303)
        csrf = self.login_form()
        body = urllib.parse.urlencode({'password': PASSWORD, 'csrf': csrf})
        self.assertEqual(self.request('POST', '/login', body, {'Cookie': f'{webauth.CSRF_COOKIE}={csrf}', 'X-Forwarded-Proto': None})[0].status, 400)

    def test_logout_needs_the_session_bound_token(self):
        cookie = self.sign_in(); session = cookie.split('=', 1)[1]
        form = lambda token: urllib.parse.urlencode({'csrf': token})
        self.assertEqual(self.request('POST', '/logout', form('nope'), {'Cookie': cookie, **HTTPS})[0].status, 403)
        self.assertEqual(self.request('POST', '/logout', form(webauth.Auth.csrf_for(session)), HTTPS)[0].status, 403)
        response, _ = self.request('POST', '/logout', form(webauth.Auth.csrf_for(session)), {'Cookie': cookie, **HTTPS})
        self.assertEqual(response.status, 303); self.assertIn('Max-Age=0', self.cookies(response)[webauth.SESSION_COOKIE])
        self.assertEqual(self.request('GET', '/tok/', headers={'Cookie': cookie})[0].status, 303)

    def test_odd_csrf_values_and_bodies_get_a_clean_refusal(self):
        csrf = self.login_form()
        body = urllib.parse.urlencode({'password': PASSWORD, 'csrf': 'caf\u00e9'})
        self.assertEqual(self.request('POST', '/login', body, {'Cookie': f'{webauth.CSRF_COOKIE}={csrf}', **HTTPS})[0].status, 403)
        response, _ = self.request('POST', '/login', 'x', {**HTTPS, 'Transfer-Encoding': 'chunked', 'Content-Length': '1'})
        self.assertEqual(response.status, 400)

    def test_no_login_form_is_served_over_plain_http(self):
        response, data = self.request('GET', '/', headers={'X-Forwarded-Proto': None})
        self.assertEqual(response.status, 400); self.assertNotIn(b'password', data)
        self.assertEqual(self.request('GET', '/', headers={'X-Forwarded-Proto': 'http'})[0].status, 400)

    def test_forms_keep_the_origin_header_and_bad_targets_get_a_400(self):
        response, _ = self.request('GET', '/')
        self.assertEqual(response.headers['Referrer-Policy'], 'same-origin')
        import socket
        for method, status in (('GET', b'400'), ('POST', b'404')):
            with socket.create_connection(('127.0.0.1', self.port), timeout=10) as raw:
                raw.sendall(f'{method} http://[bad/ HTTP/1.1\r\nHost: x\r\nX-Forwarded-Proto: https\r\nContent-Length: 0\r\n\r\n'.encode())
                self.assertIn(status, raw.recv(200).split(b'\r\n')[0])

    def test_oversized_body_is_rejected(self):
        response, _ = self.request('POST', '/login', 'password=' + 'a' * 10000, HTTPS)
        self.assertEqual(response.status, 413)

    def test_a_password_keeps_the_page_off_the_network(self):
        with self.assertRaises(OSError): web.start({'web_token': 'tok'}, host='0.0.0.0', port=0)

    def test_a_vanished_password_file_locks_the_page_instead_of_opening_it(self):
        self.assertTrue(self.auth_enabled())
        (pathlib.Path(self.directory.name) / webauth.PASSWORD_FILE).unlink()
        for path in ('/tok/', '/tok/api/leagues'):
            self.assertEqual(self.request('GET', path)[0].status, 303)
        self.assertEqual(self.post_login(PASSWORD)[0].status, 401)

    def auth_enabled(self):
        return self.request('GET', '/tok/')[0].status == 303

    def test_without_a_password_the_old_link_behaviour_is_unchanged(self):
        (pathlib.Path(self.directory.name) / webauth.PASSWORD_FILE).unlink()
        server, other, _ = web.start({'web_token': 'tok'}, host='127.0.0.1', port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), other.close()))
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=10)
        connection.request('GET', '/tok/'); self.assertEqual(connection.getresponse().status, 200)
        connection.close()

    def test_favicon_fetch_does_not_invalidate_login_csrf(self):
        csrf = self.login_form()
        fav, _ = self.request('GET', '/favicon.ico', headers={'Cookie': f'{webauth.CSRF_COOKIE}={csrf}'})
        self.assertEqual(fav.status, 204)
        self.assertNotIn(webauth.CSRF_COOKIE, self.cookies(fav))
        resp, _ = self.post_login(PASSWORD, csrf=csrf)
        self.assertEqual(resp.status, 303)
        self.assertEqual(resp.headers['Location'], '/tok/')
