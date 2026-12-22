import gzip
import http.client
import http.server
import concurrent.futures
import json
import re
import shutil
import socket
import subprocess
import threading
import unittest
import urllib.parse
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

from sportscli import app, providers, relay, web


def fake_dns(mapping):
    """Return a socket.getaddrinfo replacement backed by host -> list[ip] fixtures."""
    def lookup(host, port, *args, **kwargs):
        ips = mapping.get(host.lower().rstrip('.'))
        if ips is None:
            raise socket.gaierror(-2, f'unknown fixture host: {host}')
        out = []
        for ip in ips:
            family = socket.AF_INET6 if ':' in ip else socket.AF_INET
            sockaddr = (ip, port or 0, 0, 0) if family == socket.AF_INET6 else (ip, port or 0)
            out.append((family, socket.SOCK_STREAM, 6, '', sockaddr))
        return out
    return lookup


def bare_web():
    server = object.__new__(web.Web)
    server.token, server.lock, server.proxied = 'secret', threading.Lock(), OrderedDict()
    return server


class RewriteTests(unittest.TestCase):
    def test_full_proxy_keeps_recently_requested_playlist(self):
        server = bare_web()
        playlist, kind = b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n', 'application/vnd.apple.mpegurl'
        dns = fake_dns({'cdn.example': ['93.184.216.34']})
        with patch.object(socket, 'getaddrinfo', side_effect=dns), \
             patch.object(web, 'PROXY_LIMIT', 2), \
             patch.object(web.relay, '_download', return_value=playlist):
            active = server.register('https://cdn.example/live.m3u8', {}, '.m3u8').split('/')[-1].split('.')[0]
            stale = server.register('https://cdn.example/old.ts', {}, '.ts').split('/')[-1].split('.')[0]
            self.assertEqual(server.proxy(active), (playlist, kind))
            server.register('https://cdn.example/new.ts', {}, '.ts')
            self.assertEqual(server.proxy(active), (playlist, kind))
            with self.assertRaises(KeyError):
                server.proxy(stale)

    def test_playlist_links_come_back_through_the_proxy_with_headers(self):
        server = bare_web()
        headers = {'Referer': 'https://player.example/'}
        text = ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:6,\nseg1.ts\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1\nlow/index.m3u8?token=1\n')
        dns = fake_dns({'cdn.example': ['93.184.216.34']})
        with patch.object(socket, 'getaddrinfo', side_effect=dns):
            lines = server.rewrite(text, 'https://cdn.example/live/main.m3u8', headers).decode().splitlines()
        links = [line for line in lines if line.startswith('/secret/p/')]
        self.assertTrue(links[0].endswith('.ts'))
        self.assertTrue(links[1].endswith('.m3u8'))
        self.assertRegex(lines[1], r'URI="/secret/p/[0-9a-f]{32}\.ts"')
        targets = {url for url, saved in server.proxied.values() if saved == headers}
        self.assertEqual(targets, {'https://cdn.example/live/key.bin', 'https://cdn.example/live/seg1.ts',
                                   'https://cdn.example/live/low/index.m3u8?token=1'})

    def test_rewrite_refuses_literal_loopback_and_private_uris(self):
        bad_targets = [
            'http://127.0.0.1/secret.ts',
            'http://127.0.0.1:8080/secret.ts',
            'http://10.0.0.5/internal.ts',
            'http://192.168.1.1/router.ts',
            'http://169.254.169.254/latest/meta-data',
            'http://224.0.0.1/multicast.ts',
            'http://[::1]/loopback.ts',
            'http://[::ffff:127.0.0.1]/mapped.ts',
            'http://[64:ff9b::127.0.0.1]/nat64.ts',
            'http://[64:ff9b:1::1]/nat64-local.ts',
            'http://localhost/local.ts',
        ]
        dns = fake_dns({'cdn.example': ['93.184.216.34']})
        for uri in bad_targets:
            with self.subTest(uri=uri):
                server = bare_web()
                playlist = f'#EXTM3U\n#EXTINF:6,\n{uri}\n'
                with patch.object(socket, 'getaddrinfo', side_effect=dns), \
                     patch.object(web.relay, '_download') as download:
                    with self.assertRaises(ValueError):
                        server.rewrite(playlist, 'https://cdn.example/live/main.m3u8', {})
                download.assert_not_called()
                self.assertEqual(dict(server.proxied), {})
                # Also reject when embedded in a tag URI attribute.
                key_playlist = f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{uri}"\n#EXTINF:6,\nseg.ts\n'
                with patch.object(socket, 'getaddrinfo', side_effect=dns), \
                     patch.object(web.relay, '_download') as download:
                    with self.assertRaises(ValueError):
                        server.rewrite(key_playlist, 'https://cdn.example/live/main.m3u8', {})
                download.assert_not_called()
                self.assertNotIn(uri, {url for url, _ in server.proxied.values()})

    def test_dns_resolution_blocks_non_public_targets_and_allows_public_ones(self):
        non_public = {
            'loopback.example': ['127.0.0.1'],
            'private.example': ['10.0.0.1'],
            'linklocal.example': ['169.254.169.254'],
            'multicast.example': ['224.0.0.1'],
            'nat64.example': ['64:ff9b::127.0.0.1'],
            'nat64pub.example': ['64:ff9b::93.184.216.34'],
            'v6loop.example': ['::1'],
            'mapped.example': ['::ffff:192.168.1.1'],
            'mixed.example': ['93.184.216.34', '10.0.0.1'],
        }
        dns = fake_dns({**non_public, 'public.example': ['93.184.216.34']})
        with patch.object(socket, 'getaddrinfo', side_effect=dns):
            self.assertTrue(providers.public_url('https://public.example/live.m3u8'))
            for host in non_public:
                with self.subTest(host=host):
                    url = f'https://{host}/live.m3u8'
                    self.assertFalse(providers.public_url(url))
                    server = bare_web()
                    with self.assertRaises(ValueError):
                        server.register(url, {}, '.m3u8')
                    self.assertEqual(dict(server.proxied), {})
                    with patch.object(relay.http.client, 'HTTPSConnection') as https_conn, \
                         patch.object(relay.http.client, 'HTTPConnection') as http_conn:
                        with self.assertRaises(ValueError):
                            relay._download(url, headers={})
                    https_conn.assert_not_called()
                    http_conn.assert_not_called()

    def test_relay_download_allows_public_host_and_rejects_redirect_to_private_host(self):
        dns = fake_dns({'public.example': ['93.184.216.34'], 'private.example': ['10.0.0.2']})
        requested = []

        class FakeHTTPS:
            def __init__(self, host, port=None, timeout=None, context=None):
                self.host = host
            def request(self, method, target, headers=None):
                requested.append((self.host, target))
            def getresponse(self):
                if requested[-1][1] == '/redir-ip':
                    return SimpleNamespace(read=lambda limit: b'', will_close=True,
                                           getheader=lambda name: 'http://127.0.0.1/secret' if name == 'Location' else None,
                                           status=302, reason='Found', headers={})
                if requested[-1][1] == '/redir-dns':
                    return SimpleNamespace(read=lambda limit: b'', will_close=True,
                                           getheader=lambda name: 'https://private.example/secret' if name == 'Location' else None,
                                           status=302, reason='Found', headers={})
                return SimpleNamespace(read=lambda limit: b'public-ok', will_close=True,
                                       getheader=lambda name: None, status=200, reason='OK', headers={})
            def close(self):
                pass

        pool = relay._Pool(public_only=True)
        with patch.object(socket, 'getaddrinfo', side_effect=dns), \
             patch.object(relay, '_POOL', pool), \
             patch.object(relay.http.client, 'HTTPSConnection', FakeHTTPS), \
             patch.object(relay.http.client, 'HTTPConnection') as http_conn:
            self.assertEqual(relay._download('https://public.example/ok.ts', headers={}), b'public-ok')
            with self.assertRaises(ValueError):
                relay._download('https://public.example/redir-ip', headers={})
            with self.assertRaises(ValueError):
                relay._download('https://public.example/redir-dns', headers={})
        http_conn.assert_not_called()
        self.assertEqual(requested, [('public.example', '/ok.ts'), ('public.example', '/redir-ip'),
                                     ('public.example', '/redir-dns')])

    def test_proxy_serves_local_relay_directly_but_rejects_external_loopback(self):
        server = bare_web()
        local_calls = []

        class FakeRelay:
            base = 'http://127.0.0.1:43210'
            def get(self, path):
                local_calls.append(path)
                if path == '/m/abc.m3u8':
                    return b'#EXTM3U\n#EXTINF:2,\nhttp://127.0.0.1:43210/m/abc/0.ts\n', 'application/vnd.apple.mpegurl'
                return b'\x47' + b'\x00' * 187, 'video/mp2t'

        server.player = SimpleNamespace(relay=FakeRelay())
        with patch.object(web.relay, '_download') as download:
            link = server.register('http://127.0.0.1:43210/m/abc.m3u8', {}, '.m3u8', allow_local=True)
            key = link.split('/')[-1].split('.')[0]
            body, kind = server.proxy(key)
        download.assert_not_called()
        self.assertEqual(kind, 'application/vnd.apple.mpegurl')
        self.assertEqual(local_calls, ['/m/abc.m3u8'])
        seg_line = [line for line in body.decode().splitlines() if line.startswith('/secret/p/')][0]
        seg_key = seg_line.split('/')[-1].split('.')[0]
        with patch.object(web.relay, '_download') as download:
            seg_body, seg_kind = server.proxy(seg_key)
        download.assert_not_called()
        self.assertEqual((seg_body[:1], seg_kind), (b'\x47', 'video/mp2t'))
        # An external playlist must still not be allowed to register local relay URLs.
        dns = fake_dns({'cdn.example': ['93.184.216.34']})
        with patch.object(socket, 'getaddrinfo', side_effect=dns):
            with self.assertRaises(ValueError):
                server.rewrite('#EXTM3U\n#EXTINF:2,\nhttp://127.0.0.1:43210/m/abc/0.ts\n',
                               'https://cdn.example/live/main.m3u8', {})



    def test_phone_play_can_proxy_the_ppv_helper_but_not_other_loopback(self):
        server = bare_web()
        helper = app.RESOLVER + '/stream/live.m3u8'
        other = 'http://127.0.0.1:8000/secret.ts'
        with self.assertRaises(ValueError):
            server.register(helper, {}, '.m3u8')
        with self.assertRaises(ValueError):
            server.register(other, {}, '.ts', allow_local=True)
        with self.assertRaises(ValueError):
            server.register('http://127.0.0.1:38766/stream/live.m3u8', {}, '.m3u8', allow_local=True)
        link = server.register(helper, {}, '.m3u8', allow_local=True)
        key = link.split('/')[-1].split('.')[0]
        playlist = b'#EXTM3U\n#EXTINF:2,\n' + (app.RESOLVER + '/stream/seg.ts\n').encode()

        def fake_fetch(url, headers, timeout=20, limit=None):
            if url.endswith('live.m3u8'):
                return playlist
            if url.endswith('seg.ts'):
                return b'\x47' + b'\x00' * 187
            raise AssertionError(url)

        with patch.object(server, '_fetch_ppv', side_effect=fake_fetch), \
             patch.object(web.relay, '_download') as download:
            body, kind = server.proxy(key)
        download.assert_not_called()
        self.assertEqual(kind, 'application/vnd.apple.mpegurl')
        seg_line = [line for line in body.decode().splitlines() if line.startswith('/secret/p/')][0]
        seg_key = seg_line.split('/')[-1].split('.')[0]
        with patch.object(server, '_fetch_ppv', side_effect=fake_fetch), \
             patch.object(web.relay, '_download') as download:
            seg_body, seg_kind = server.proxy(seg_key)
        download.assert_not_called()
        self.assertEqual((seg_body[:1], seg_kind), (b'\x47', 'video/mp2t'))
        dns = fake_dns({'cdn.example': ['93.184.216.34']})
        with patch.object(socket, 'getaddrinfo', side_effect=dns):
            # A public playlist still cannot opt into the helper, and a helper playlist
            # may include a public segment but not an unrelated loopback address.
            with self.assertRaises(ValueError):
                server.rewrite('#EXTM3U\n#EXTINF:2,\n' + helper + '\n',
                               'https://cdn.example/live/main.m3u8', {})
            rewritten = server.rewrite('#EXTM3U\n#EXTINF:2,\nhttps://cdn.example/seg.ts\n',
                                       helper, {}, allow_local=True)
            self.assertTrue(any(line.startswith('/secret/p/') and line.endswith('.ts')
                                for line in rewritten.decode().splitlines()))
            with self.assertRaises(ValueError):
                server.rewrite('#EXTM3U\n#EXTINF:2,\n' + other + '\n',
                               helper, {}, allow_local=True)


    def test_ppv_helper_redirects_to_unrelated_loopback_are_rejected(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == "/ok.m3u8":
                    body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:8000/secret.ts")
                self.send_header("Content-Length", "0")
                self.end_headers()
        helper = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = helper.server_address[1]
        worker = threading.Thread(target=helper.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            with patch.object(app, "RESOLVER", f"http://127.0.0.1:{port}"):
                server = bare_web()
                ok = server._fetch_ppv(f"http://127.0.0.1:{port}/ok.m3u8", {})
                self.assertTrue(ok.lstrip().startswith(b"#EXTM3U"))
                with self.assertRaises(ValueError):
                    server._fetch_ppv(f"http://127.0.0.1:{port}/bounce", {})
        finally:
            helper.shutdown()
            helper.server_close()


class ListingTests(unittest.TestCase):
    def test_phone_backups_prefer_resolution_when_speed_has_the_same_headroom(self):
        feeds = [app.Feed('S', f'Source {i}', side=side, url=f'https://example.com/{i}', kind='direct')
                 for i, side in enumerate(('home', 'home', 'home', 'home', 'away'))]
        listing = web.Listing(feeds)
        listing.checks = {1: ('OK', 540, 3.0), 2: ('OK', 1080, 2.2), 3: ('OK', 2160, .9), 4: ('OK', 2160, 4.0)}
        self.assertEqual(bare_web().backups(listing, 0), [2, 1])

    def test_terminal_backups_share_backup_rank(self):
        player = app.App.__new__(app.App)
        player.dual_stream, player.feed_context = True, 'live'
        player.hidden_feeds, player.manual_status = set(), {}
        feeds = [app.Feed('S', f'Source {i}', side=side, url=f'https://example.com/{i}', kind='direct')
                 for i, side in enumerate(('home', 'home', 'home', 'home', 'away'))]
        player.feeds = feeds
        player.auto_checks = {id(feeds[i]): 'OK' for i in (1, 2, 3, 4)}
        player.auto_heights = {id(feeds[1]): 540, id(feeds[2]): 1080, id(feeds[3]): 2160, id(feeds[4]): 2160}
        player.auto_speeds = {id(feeds[1]): 3.0, id(feeds[2]): 2.2, id(feeds[3]): 0.9, id(feeds[4]): 4.0}
        self.assertEqual(player.backup_candidates(feeds[0]), [feeds[2], feeds[1]])

    def test_working_sources_rank_by_smoothness_and_failed_ones_fill_up_to_five(self):
        feeds = [app.Feed('S', f'Source {i}', kind='sf') for i in range(7)]
        listing = web.Listing(feeds)
        listing.checks = {0: ('Failed', None, None), 1: ('OK', 720, 0.9), 2: ('OK', 540, 3.0),
                          3: ('HTTP 404', None, None), 4: ('Failed', None, None),
                          5: ('Failed', None, None), 6: ('Failed', None, None)}
        rows = listing.rows()
        self.assertEqual([row['i'] for row in rows[:2]], [2, 1])
        self.assertTrue(rows[0]['status'].startswith('Smooth'))
        self.assertTrue(rows[1]['status'].startswith('May lag'))
        self.assertEqual(sum(not row['hidden'] for row in rows), web.MIN_VISIBLE)
        self.assertTrue(all(row['failed'] for row in rows[2:]))

    def test_source_check_state_and_listed_resolution_are_available_to_the_phone(self):
        listing = web.Listing([app.Feed('S', 'One | 540p'), app.Feed('S', 'Two | 1080p')])
        listing.checks[1] = ('checking', None, None)
        rows = listing.rows()
        self.assertEqual([row['i'] for row in rows], [1, 0])
        self.assertTrue(rows[0]['checking'])
        self.assertFalse(rows[1]['checking'])


class PhoneHTTPTests(unittest.TestCase):
    def _serve(self, **patches):
        server, state, _ = web.start({'web_token': 'fixture'}, '127.0.0.1', 0)
        worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        worker.start()
        return server, state

    def test_channel_directory_is_smaller_for_clients_that_accept_gzip(self):
        channels = [{'name': f'Fixture channel {i}', 'featured': False, 'count': 1} for i in range(200)]
        with patch.object(web, 'addresses', return_value=['127.0.0.1']), \
             patch.object(web.Web, 'channel_list', return_value=channels):
            server, state = self._serve()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                try:
                    connection.request('GET', '/fixture/api/channels', headers={'Accept-Encoding': 'gzip;q=0'})
                    plain = connection.getresponse()
                    self.assertEqual(plain.status, 200)
                    self.assertIsNone(plain.getheader('Content-Encoding'))
                    self.assertEqual(plain.getheader('Vary'), 'Accept-Encoding')
                    payload = plain.read()
                    connection.request('GET', '/fixture/api/channels', headers={'Accept-Encoding': 'gzip, br'})
                    compressed = connection.getresponse()
                    self.assertEqual(compressed.status, 200)
                    self.assertEqual(compressed.getheader('Content-Encoding'), 'gzip')
                    self.assertEqual(compressed.getheader('Vary'), 'Accept-Encoding')
                    body = compressed.read()
                    self.assertLess(len(body), len(payload))
                    self.assertEqual(gzip.decompress(body), payload)
                finally:
                    connection.close()
            finally:
                server.shutdown()
                server.server_close()
                state.close()

    def test_slashless_token_url_redirects_to_trailing_slash_and_routes_work(self):
        with patch.object(web, 'addresses', return_value=['127.0.0.1']):
            server, state = self._serve()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                try:
                    connection.request('GET', '/fixture')
                    redirect = connection.getresponse()
                    redirect.read()
                    self.assertIn(redirect.status, (301, 308))
                    self.assertEqual(redirect.getheader('Location'), '/fixture/')

                    connection.request('GET', '/fixture/', headers={'Accept-Encoding': 'gzip'})
                    page = connection.getresponse()
                    self.assertEqual(page.status, 200)
                    self.assertEqual(page.getheader('Content-Encoding'), 'gzip')
                    self.assertEqual(page.getheader('Vary'), 'Accept-Encoding')
                    html_body = gzip.decompress(page.read()).decode('utf-8')
                    self.assertIn('Sports CLI', html_body)

                    connection.request('GET', '/fixture/api/leagues')
                    leagues = connection.getresponse()
                    self.assertEqual(leagues.status, 200)
                    data = json.loads(leagues.read())
                    self.assertTrue(any(item['id'] == 'nba' for item in data))

                    connection.request('GET', '/fixture?tv=1')
                    redirect = connection.getresponse()
                    redirect.read()
                    self.assertEqual(redirect.getheader('Location'), '/fixture/?tv=1')

                    for path in ('/wrong', '/fixtureX/', '/api/leagues'):
                        connection.request('GET', path)
                        missing = connection.getresponse()
                        missing.read()
                        self.assertEqual(missing.status, 404, path)
                finally:
                    connection.close()
            finally:
                server.shutdown()
                server.server_close()
                state.close()


class TvAddressTests(unittest.TestCase):
    def test_play_adds_the_home_network_address_for_airplay(self):
        page = web.Web.__new__(web.Web)
        page.tv_origin = 'http://192.168.1.5:8765'
        self.assertEqual(page.with_tv_url({'url': '/t/p/a.m3u8'})['tv_url'], 'http://192.168.1.5:8765/t/p/a.m3u8')
        page.tv_origin = None  # password mode, or listening only on this computer
        self.assertNotIn('tv_url', page.with_tv_url({'url': '/t/p/a.m3u8'}))


class PhonePlayerScriptTests(unittest.TestCase):
    def test_the_smart_tv_script_is_built_from_this_page(self):
        import hashlib, pathlib
        built = pathlib.Path(web.__file__).with_name('tv-compat.js').read_text(encoding='utf-8')
        current = hashlib.sha256(web.page_script().encode()).hexdigest()
        self.assertIn('// page script ' + current, built, 'run scripts/build-tv-compat.sh')

    def test_served_dashboard_parses_without_new_tv_incompatible_syntax(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        script = re.search(r'<script>(.*)</script>', web.PAGE, re.S).group(1)
        # Stock Node ships Acorn. Keep a year ceiling on syntax in the *served*
        # script; executing it in current Node alone cannot catch these errors.
        check = """
const fs = require('fs');
let acorn;
try { acorn = require('internal/deps/acorn/acorn/dist/acorn'); }
catch (e) { process.exit(77); }
acorn.parse(fs.readFileSync(0, 'utf8'), {ecmaVersion: 2017});
"""
        result = subprocess.run([node, '--expose-internals', '-e', check],
                                input=script, text=True, capture_output=True, timeout=10)
        if result.returncode == 77:
            self.skipTest('bundled Acorn not available')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_retry_runs_when_paused_by_failure_but_stops_on_user_pause(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        match = re.search(r'<script>(.*)</script>', web.PAGE, re.S)
        self.assertIsNotNone(match)
        script_src = match.group(1)
        harness = r'''
const vm = require('vm');
const assert = require('assert');
const fs = require('fs');

const pageScript = fs.readFileSync(0, 'utf8');

function makeElement(id) {
  const listeners = {};
  const el = {
    id,
    style: {},
    innerHTML: '',
    textContent: '',
    paused: false,
    ended: false,
    error: null,
    currentTime: 10,
    classList: { add() {}, remove() {} },
    setAttribute() {},
    querySelector() { return null; },
    addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
    emit(name, ev = {}) { for (const fn of (listeners[name] || [])) fn(ev); },
    play() { this.paused = false; return Promise.resolve(); },
    pause() { this.paused = true; this.emit('pause'); },
    load() { this.paused = true; this.emit('pause'); },
    getAttribute(name) { return this[name]; },
    removeAttribute() {},
    canPlayType() { return ''; },
  };
  return el;
}

const elements = {
  view: makeElement('view'),
  status: makeElement('status'),
  video: makeElement('video'),
  'player-wrap': makeElement('player-wrap'),
  'jump-live': makeElement('jump-live'),
  cast: makeElement('cast'),
  'cast-panel': makeElement('cast-panel'),
  title: makeElement('title'),
  back: makeElement('back'),
  games: makeElement('games'),
  'tab-sports': makeElement('tab-sports'),
  'tab-tv': makeElement('tab-tv'),
  'tab-replays': makeElement('tab-replays'),
  'tab-search': makeElement('tab-search'),
};
const chips = makeElement('chips');
elements.view.querySelector = sel => (sel === '.chips' ? chips : null);
elements.view.querySelectorAll = () => [];

let nextTimer = 1;
const timers = new Map();
function setTimeoutFake(fn, ms) {
  const id = nextTimer++;
  timers.set(id, {fn, ms});
  return id;
}
function clearTimeoutFake(id) { timers.delete(id); }
function runNextTimer() {
  const first = timers.entries().next();
  if (first.done) return false;
  const [id, entry] = first.value;
  timers.delete(id);
  entry.fn();
  return true;
}

const hlsInstances = [];
class FakeHls {
  static isSupported() { return true; }
  static Events = { ERROR: 'hlsError' };
  static ErrorTypes = { NETWORK_ERROR: 'networkError', MEDIA_ERROR: 'mediaError' };
  static ErrorDetails = { MANIFEST_LOAD_ERROR: 'manifestLoadError', MANIFEST_LOAD_TIMEOUT: 'manifestLoadTimeout' };
  constructor() {
    this.handlers = {};
    this.startedLoads = 0;
    this.destroyed = false;
    hlsInstances.push(this);
  }
  on(ev, fn) { this.handlers[ev] = fn; }
  loadSource(url) { this.url = url; }
  attachMedia(video) { this.media = video; }
  startLoad() { this.startedLoads++; }
  destroy() {
    this.destroyed = true;
    // Simulate media element pausing during teardown.
    elements.video.paused = true;
    elements.video.emit('pause');
  }
  triggerFatal(type = FakeHls.ErrorTypes.MEDIA_ERROR, details = 'fatal') {
    this.handlers[FakeHls.Events.ERROR](FakeHls.Events.ERROR, {fatal: true, type, details});
  }
}

const sandbox = {
  document: {
    addEventListener() {},
    getElementById: id => elements[id],
    createElement: () => ({ remove() {} }),
    head: { append(s) { sandbox.window.Hls = FakeHls; s.onload(); }, appendChild(s) { this.append(s); } },
  },
  window: {},
  navigator: { userAgent: 'Mozilla/5.0 Chrome/131.0' },
  location: { hash: '' },
  MediaError: { MEDIA_ERR_NETWORK: 2 },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve([]) }),
  setTimeout: setTimeoutFake,
  clearTimeout: clearTimeoutFake,
  addEventListener() {},
  scrollTo() {},
  console,
};
sandbox.window = sandbox;
Object.defineProperty(sandbox, 'localStorage', { get() { throw new Error('Storage disabled'); } });
vm.createContext(sandbox);
vm.runInContext(pageScript, sandbox);

(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements.games.innerHTML, /No live or upcoming games/, 'schedule must boot with storage blocked');
  // 1. Fatal HLS error when media element is paused from stream failure (not user pause) must retry.
  sandbox.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({url: '/secret/p/a.m3u8', note: ''}) });
  const btn = { querySelector: () => ({ textContent: 'Stream 1' }), classList: { add() {}, remove() {} } };
  await sandbox.play('league=nba&game=1', 0, btn);
  assert.strictEqual(hlsInstances.length, 1);
  elements.video.emit('playing');
  // Stream fails and leaves the video element paused with no MediaError.
  elements.video.paused = true;
  elements.video.error = null;
  hlsInstances[0].triggerFatal(FakeHls.ErrorTypes.MEDIA_ERROR, 'bufferStalled');
  assert.strictEqual(timers.size, 1, 'retry timer should be scheduled when paused due to stream failure');
  assert.strictEqual(runNextTimer(), true);
  assert.strictEqual(hlsInstances.length, 2, 'fatal media error should recreate Hls instance');
  assert.strictEqual(hlsInstances[0].destroyed, true);

  // Teardown pause during recreate must not mark the session as user-paused.
  elements.video.paused = true;
  hlsInstances[1].triggerFatal(FakeHls.ErrorTypes.MEDIA_ERROR, 'secondFailure');
  assert.strictEqual(timers.size, 1, 'teardown pause must not block subsequent retry');

  // 2. Explicit user pause cancels pending retry and suppresses further retries.
  elements.video.paused = true;
  elements.video.emit('pause');
  assert.strictEqual(timers.size, 0, 'user pause must cancel pending retry timer');
  hlsInstances[1].triggerFatal(FakeHls.ErrorTypes.MEDIA_ERROR, 'whileUserPaused');
  assert.strictEqual(timers.size, 0, 'user pause must suppress new retries');

  // 3. User resuming playback re-enables retries.
  elements.video.paused = false;
  elements.video.emit('play');
  hlsInstances[1].triggerFatal(FakeHls.ErrorTypes.MEDIA_ERROR, 'afterResume');
  assert.strictEqual(timers.size, 1, 'resuming playback must re-enable auto-retry');
  sandbox.stop();

  // 4. Stale play() promise completing after user started another source must be ignored.
  let resolveFirst;
  const firstPromise = new Promise(r => { resolveFirst = r; });
  let calls = 0;
  sandbox.fetch = () => {
    calls++;
    if (calls === 1) return firstPromise;
    return Promise.resolve({ ok: true, json: () => Promise.resolve({url: '/secret/p/second.m3u8', note: ''}) });
  };
  const countBefore = hlsInstances.length;
  const p1 = sandbox.play('league=nba&game=1', 0, btn);
  const p2 = sandbox.play('league=nba&game=1', 1, btn);
  await p2;
  resolveFirst({ ok: true, json: () => Promise.resolve({url: '/secret/p/first.m3u8', note: ''}) });
  await p1;
  assert.strictEqual(hlsInstances.length, countBefore + 1, 'stale play session must not create an Hls player');
  assert.strictEqual(hlsInstances[hlsInstances.length - 1].url, '/secret/p/second.m3u8');
  sandbox.stop();

  // The source list stays put: checks finishing and sources failing change labels, never the order.
  const src = (i, extra = {}) => Object.assign({i, name: 'S' + i, side: '-', quality: '', status: 'Checking', detail: '',
    failed: false, hidden: false, ok: false, checking: true}, extra);
  const done = (i, extra = {}) => src(i, Object.assign({checking: false, ok: true, status: 'OK'}, extra));
  const bad = i => done(i, {ok: false, failed: true, hidden: true, status: 'Failed'});
  let listing = {revision: 'r1', version: 1, sources: [src(0), src(1), src(2)]};
  const asked = [];
  const flush = async () => { for (let n = 0; n < 8; n++) await new Promise(resolve => setImmediate(resolve)); };
  const shownOrder = () => [...elements.view.innerHTML.matchAll(/data-act="play"[^>]*data-i="(\d+)"/g)].map(m => +m[1]);
  sandbox.fetch = async path => {
    asked.push(path);
    if (path.startsWith('api/sources')) return {ok: true, json: async () => listing};
    if (path.includes('&i=1')) return {ok: false, status: 502, json: async () => ({error: 'Source unavailable'})};
    return {ok: true, json: async () => ({url: '/secret/p/auto' + asked.length + '.m3u8', i: 2, revision: 'r1', height: 1080})};
  };
  for (const el of Object.values(elements)) el.setAttribute = () => {};  // lets the page's own navigation run
  sandbox.location.hash = '#/game/nba/1';
  sandbox.go();
  await flush();
  assert.deepStrictEqual(shownOrder(), [], 'nothing to choose from until a source passes');
  assert.ok(/data-act="watch">/.test(elements.view.innerHTML), 'Watch now works while sources are checked');
  listing = {revision: 'r1', version: 2, sources: [done(0)], best: [0, 1, 2]};
  runNextTimer(); await flush();
  assert.ok(asked[asked.length - 1].includes('&since=1&revision=r1'), 'follow-ups ask only for what changed');
  assert.deepStrictEqual(shownOrder(), [0]);
  listing = {revision: 'r1', version: 3, sources: [done(2), bad(1)], best: [2, 0, 1]};
  runNextTimer(); await flush();
  assert.deepStrictEqual(shownOrder(), [0, 2], 'a source that passes joins below; the ones on screen stay put');
  assert.ok(elements.view.innerHTML.includes('Show 1 more'), 'sources that failed are out of the way');
  assert.ok(elements.view.innerHTML.includes('data-act="sort"'), 'sorting is offered, not imposed');
  asked.length = 0;
  listing = {revision: 'r1', version: 3, sources: [], best: [2, 0, 1]};
  await sandbox.play('league=nba&game=1', 1, btn, true, 'r1', 'k1'); await flush();
  assert.ok(asked[0].includes('&revision=r1&key=k1'));
  assert.ok(!asked.some(path => path.includes('refresh=1')), 'a source that fails must not reload the whole list');
  assert.deepStrictEqual(shownOrder(), [0, 2, 1], 'the source just tapped stays in sight, below');

  // Watch now: the server picks; a connection that cannot keep up asks for a lighter source, once per step.
  asked.length = 0;
  FakeHls.Events.FRAG_LOADED = 'fragLoaded';
  await sandbox.play('league=nba&game=1', 'auto', btn, true); await flush();
  assert.ok(asked[0].includes('&i=auto') && !asked[0].includes('cap='));
  let live = hlsInstances[hlsInstances.length - 1];
  elements.video.emit('playing');
  const fragment = seconds => live.handlers.fragLoaded('x', {frag: {duration: 4, stats: {loading: {start: 0, end: seconds * 1000}}}});
  fragment(5); fragment(1); fragment(5);
  assert.ok(!asked.some(path => path.includes('cap=')), 'one slow piece now and then is not a slow connection');
  fragment(5);
  while (!asked.some(path => path.includes('cap=')) && runNextTimer()) await flush();
  assert.ok(asked.some(path => path.includes('&i=auto') && path.includes('cap=720')), 'two in a row ask for 720p or less');
  await flush();
  sandbox.stop();
  delete FakeHls.Events.FRAG_LOADED;
  timers.clear();

  // A smart TV claims native HLS, but its built-in player gives up on a source switch: it gets hls.js.
  sandbox.navigator.userAgent = 'Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/537.36 SamsungBrowser/2.2 TV Safari/537.36';
  assert.strictEqual(Boolean(sandbox.smartTv()), true, 'a Samsung TV browser must count as a smart TV');
  sandbox.navigator.userAgent = 'iPhone Safari/18';
  assert.strictEqual(Boolean(sandbox.smartTv()), false, 'an iPhone is not a smart TV');
  elements.video.canPlayType = () => 'maybe';
  let opens = 0;
  sandbox.fetch = async () => ({ok: true, json: async () => ({url: '/secret/p/native-' + (++opens) + '.m3u8'})});
  await sandbox.play('league=nba&game=1', 0, btn);
  elements.video.emit('playing');
  elements.video.emit('waiting');
  assert.strictEqual(runNextTimer(), true, 'native video without progress must have a stall timer');
  assert.strictEqual(runNextTimer(), true, 'native stalls must schedule a recovery');
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(opens, 2, 'native recovery must ask the server for a fresh stream URL');
  assert.strictEqual(elements.video.src, '/secret/p/native-2.m3u8');
  elements.video.emit('playing');
  elements.video.pause();
  assert.strictEqual(timers.size, 0, 'native user pause must cancel recovery');
  sandbox.stop();

  // 5. AirPlay: the TV fetches the stream itself, so it gets the home-network address, and the page
  // never reloads the stream for a stall it cannot see.
  sandbox.fetch = async () => ({ok: true, json: async () => ({url: '/secret/p/tv.m3u8', tv_url: 'http://192.168.1.5:8765/secret/p/tv.m3u8'})});
  await sandbox.play('league=nba&game=1', 0, btn);
  assert.strictEqual(elements.video.src, '/secret/p/tv.m3u8', 'the phone plays the address it opened the page by');
  elements.video.emit('playing');
  elements.video.webkitCurrentPlaybackTargetIsWireless = true;
  elements.video.emit('webkitcurrentplaybacktargetiswirelesschanged');
  assert.strictEqual(elements.video.src, 'http://192.168.1.5:8765/secret/p/tv.m3u8', 'AirPlay must hand the TV a reachable address');
  elements.video.emit('waiting');
  assert.strictEqual(timers.size, 0, 'no stall recovery while a TV plays the stream');
  elements.video.webkitCurrentPlaybackTargetIsWireless = false;
  elements.video.emit('webkitcurrentplaybacktargetiswirelesschanged');
  assert.strictEqual(elements.video.src, '/secret/p/tv.m3u8', 'back on the phone, the phone address returns');

  // A link on the same site (password mode) is played from the start, so AirPlay changes nothing.
  sandbox.fetch = async () => ({ok: true, json: async () => ({url: '/secret/p/s.m3u8', tv_url: '/secret/tv/k/s.m3u8'})});
  await sandbox.play('league=nba&game=1', 0, btn);
  assert.strictEqual(elements.video.src, '/secret/tv/k/s.m3u8', 'a same-site TV link plays from the start');
  elements.video.webkitCurrentPlaybackTargetIsWireless = true;
  elements.video.emit('webkitcurrentplaybacktargetiswirelesschanged');
  assert.strictEqual(elements.video.src, '/secret/tv/k/s.m3u8', 'AirPlay does not swap a same-site link');
  elements.video.webkitCurrentPlaybackTargetIsWireless = false;

  // 6. An episode file: a slow download is never reloaded, and any reload goes back to where it was.
  sandbox.fetch = async () => ({ok: true, json: async () => ({url: '/secret/media/show.mp4', tv_url: '/secret/tv/l/media/show.mp4'})});
  await sandbox.play('channel=show', 0, btn, false);
  elements.video.emit('playing');
  for (const id of [...timers.keys()]) timers.delete(id);
  elements.video.paused = false; elements.video.currentTime = 600; elements.video.emit('timeupdate');
  elements.video.emit('waiting');
  assert.strictEqual(timers.size, 0, 'a slow episode download must not schedule a reload');
  elements.video.currentTime = 0; elements.video.emit('loadedmetadata');
  assert.strictEqual(elements.video.currentTime, 600, 'a reloaded episode resumes where it was, not at the start');
  assert.strictEqual(elements.video.src, '/secret/tv/l/media/show.mp4', 'an episode plays through its TV link');
  sandbox.stop();
  console.log('OK');
})().catch(err => { console.error(err); process.exit(1); });
'''
        result = subprocess.run([node, '-e', harness], input=script_src, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, msg=f'stdout={result.stdout}\nstderr={result.stderr}')
        self.assertEqual(result.stdout.strip(), 'OK')


class HedgedFetchTests(unittest.TestCase):
    def make(self, *answers):
        w = web.Web({}, 'tok'); self.addCleanup(w.close)
        w.HEDGE_PLAYLIST = w.HEDGE_SEGMENT = .05
        left, calls, hang = list(answers), [], threading.Event()
        self.addCleanup(hang.set)
        def fetch():
            answer = left.pop(0); calls.append(answer)
            if answer == 'hang': hang.wait(5); raise TimeoutError('hung')
            if isinstance(answer, Exception): raise answer
            return answer
        return w, fetch, calls

    def test_a_hung_request_is_asked_again(self):
        w, fetch, calls = self.make('hang', b'video')
        self.assertEqual(w.hedged(fetch, 'https://cdn.example/1.ts'), b'video')
        self.assertEqual(calls, ['hang', b'video'])

    def test_a_quick_answer_or_error_is_not_repeated(self):
        w, fetch, calls = self.make(b'video')
        self.assertEqual(w.hedged(fetch, 'https://cdn.example/1.ts'), b'video')
        w, fetch, calls = self.make(ValueError('gone'), b'never')
        with self.assertRaises(ValueError): w.hedged(fetch, 'https://cdn.example/1.ts')
        self.assertEqual(len(calls), 1)


class SourceDiscoveryTests(unittest.TestCase):
    def make_web(self):
        w = web.Web({}, 'tok'); self.addCleanup(w.close)
        w.games['nba', '1'] = object()
        return w

    @staticmethod
    def feeds(source, count, kind='direct', side='unknown'):
        return [app.Feed(source, f'{source} {i}', side=side, url=f'https://{source.lower()}.example/{i}', kind=kind) for i in range(count)]

    def test_a_slow_provider_does_not_hold_up_the_others(self):
        w, slow = self.make_web(), threading.Event()
        def late(): slow.wait(5); return self.feeds('Slow', 1)
        with patch.object(app, 'feed_tasks', return_value=[('Fast', lambda: self.feeds('Fast', 2)), ('Slow', late)]), \
             patch.object(w.player, 'auto_probe', return_value={'height': 720, 'speed': 3}):
            query = {'league': 'nba', 'game': '1'}
            first = w.sources_payload(query)
            self.assertTrue(first['loading'])
            self.assertEqual({row['name'] for row in first['sources']}, {'Fast / Fast 0', 'Fast / Fast 1'})
            slow.set()
            names, version = set(), first['version']
            for _ in range(20):
                news = w.sources_payload({**query, 'since': str(version), 'revision': first['revision']})
                version = news['version']; names |= {row['name'] for row in news['sources']}
                if not news['loading'] and not any(c[0] == 'checking' for c in w.listing(query).checks.values()): break
            self.assertIn('Slow / Slow 0', names)
            self.assertEqual(news['revision'], first['revision'], 'sources that arrive later do not renumber the list')
            quiet = w.sources_payload({**query, 'since': str(version), 'revision': first['revision']})
        self.assertEqual(quiet['sources'], [], 'only rows that changed are sent')

    def test_checks_stop_once_there_is_plenty_to_choose_from(self):
        w, probed = self.make_web(), []
        w.checks.shutdown(); w.checks = concurrent.futures.ThreadPoolExecutor(1)
        with patch.object(app, 'feed_tasks', return_value=[('A', lambda: self.feeds('A', 30))]), \
             patch.object(w.player, 'auto_probe', side_effect=lambda feed: probed.append(feed) or {'height': 720, 'speed': 3}):
            query = {'league': 'nba', 'game': '1'}
            found = w.listing(query)
            self.wait_for(lambda: not any(c[0] == 'checking' for c in found.checks.values()))
            self.assertEqual(len(probed), web.ENOUGH_GOOD)
            w.sources_payload({**query, 'all': '1'})
            self.wait_for(lambda: len(probed) == 30)

    def test_providers_that_work_are_checked_first(self):
        w = self.make_web()
        w.provider_record = {'Bad': (0, 9), 'Good': (5, 0)}
        found = web.Listing(self.feeds('Bad', 2) + self.feeds('Good', 2))
        order = []
        with patch.object(w.checks, 'submit', side_effect=lambda fn, name, found, index: order.append(index)):
            w.start_checks('g', found, range(4))
        self.assertEqual(order, [2, 3, 0, 1])

    def test_a_source_chosen_from_an_older_list_is_found_by_its_key(self):
        feeds = self.feeds('A', 3)
        old, new = web.Listing(feeds), web.Listing(feeds[::-1])
        self.assertEqual(new.index_of({'i': '0', 'revision': old.revision, 'key': old.key(0)}), 2)
        with self.assertRaises(ValueError): new.index_of({'i': '0', 'revision': old.revision})

    def wait_for(self, done):
        import time
        end = time.monotonic() + 5
        while not done():
            self.assertLess(time.monotonic(), end, 'timed out'); time.sleep(.01)


class WebFeatureParityTests(unittest.TestCase):
    def make_web(self):
        w = web.Web({}, 'tok')
        self.addCleanup(w.close)
        return w

    def test_game_list_respects_day_parameter(self):
        import datetime as dt
        w = self.make_web()
        seen = []
        game = SimpleNamespace(id='1', title='Lakers at Celtics', state='pre',
                               start=dt.datetime(2026, 12, 5, 20, 0), broadcasts=['ESPN'])
        with patch.object(app, 'get_games', side_effect=lambda d, lg: (seen.append((d, lg)), [game])[1]):
            rows = w.game_list('nba', '2026-12-05')
        self.assertEqual(seen, [(dt.date(2026, 12, 5), 'nba')])
        self.assertEqual(rows[0]['title'], 'Lakers at Celtics')

    def test_game_link_loads_sources_without_opening_the_schedule_first(self):
        import datetime as dt
        w = self.make_web()
        game = SimpleNamespace(id='1', title='Lakers at Celtics', state='live',
                               start=dt.datetime(2026, 12, 5, 20, 0), broadcasts=['ESPN'])
        feed = app.Feed('PPV', 'Home', url='https://example.com/player', kind='ppv')
        with patch.object(app, 'get_games', return_value=[game]) as schedule, \
             patch.object(app, 'fetch_feeds', return_value=([feed], [])), \
             patch.object(w.player, 'ppv_ready', return_value=False):
            rows = w.listing({'league': 'nba', 'game': '1', 'day': '2026-12-05'}).rows()
        schedule.assert_called_once_with(dt.date(2026, 12, 5), 'nba')
        self.assertEqual([row['name'] for row in rows], ['PPV / Home'])

    def test_ppv_checks_update_the_mobile_ranking(self):
        w = self.make_web()
        w.games['nba', '1'] = object()
        feed = app.Feed('PPV', 'Home', url='https://example.com/player', kind='ppv')
        other = app.Feed('Other', 'Home | 2160p', url='https://example.com/listing', kind='web')
        result_ready = threading.Event()

        def inspect(*args, **kwargs):
            self.assertTrue(result_ready.wait(3))
            return {'height': 1080, 'speed': 3}

        with patch.object(app, 'fetch_feeds', return_value=([other, feed], [])), \
             patch.object(w.player, 'ppv_ready', return_value=True), \
             patch.object(w.player, 'resolve_feed', return_value=('http://127.0.0.1:38765/fixture.m3u8', {})), \
             patch.object(app.grading, 'inspect_stream', side_effect=inspect):
            listing = w.listing({'league': 'nba', 'game': '1'})
            try:
                self.assertTrue(listing.rows()[0]['checking'])
            finally:
                result_ready.set()
            w.checks.shutdown(wait=True)
        row = listing.rows()[0]
        self.assertEqual((row['name'], row['status'], row['quality']), ('PPV / Home', 'Smooth', '1080p'))

    def test_replays_and_replay_listing_disable_backups(self):
        w = self.make_web()
        raw_item = web.replays.Replay('ReplaySite', 'Lakers vs Celtics - December 5, 2026', 'https://example.com/1')
        server = web.replays.ReplayServer('HD', 'https://example.com/embed/1', 'https://example.com/')
        with patch.object(web.replays, 'recent', return_value=[raw_item]), \
             patch.object(web.replays, 'servers', return_value=[server]):
            rep_list = w.replays_list('nba')
            self.assertEqual(len(rep_list), 1)
            rid = rep_list[0]['id']
            listing = w.listing({'replay': rid})
            self.assertFalse(listing.live)
            self.assertEqual(w.backups(listing, 0), [])

    def test_search_finds_games_channels_and_replays(self):
        import datetime as dt
        w = self.make_web()
        game = SimpleNamespace(id='9', title='Los Angeles Lakers at Boston Celtics', state='live',
                               start=dt.datetime(2026, 12, 6, 20, 0), broadcasts=['ABC'])
        chan = SimpleNamespace(name='NBA TV', featured=True, sources=[SimpleNamespace(provider='P', label='NBA TV', url='https://x', kind='direct', headers={}, referer='')])
        with patch.object(app, 'get_games', side_effect=lambda d, lg: [game] if lg == 'nba' else []), \
             patch.object(w, 'directory', return_value=[chan]), \
             patch.object(web.replays, 'catalogs', return_value=[]):
            res = w.search('lakers')
        self.assertEqual(len(res['games']), 1)
        self.assertEqual(res['games'][0]['id'], '9')

    def test_play_skips_backup_when_backup_zero(self):
        w = self.make_web()
        f1 = app.Feed('A', 'Main', url='https://a.example/1.m3u8', kind='direct')
        f2 = app.Feed('B', 'Backup', url='https://b.example/2.m3u8', kind='direct')
        w.listings['c:ESPN'] = web.Listing([f1, f2], live=True)
        with patch.object(w.player, 'resolve_feed', return_value=('https://cdn.example/main.m3u8', {})), \
             patch.object(w.player, 'merge_backup') as merge_mock, \
             patch.object(w, 'register', return_value='/tok/p/abc.m3u8'):
            out = w.play({'channel': 'ESPN', 'i': '0', 'backup': '0'})
        merge_mock.assert_not_called()
        self.assertEqual(out['url'], '/tok/p/abc.m3u8')

    def test_play_says_when_backups_were_merged_so_the_page_waits_out_a_switch(self):
        w = self.make_web()
        feeds = [app.Feed(n, n, url=f'https://{n}.example/1.m3u8', kind='direct') for n in 'ab']
        for merged_url, expected in (('https://merged.example/m.m3u8', True), ('https://cdn.example/main.m3u8', None)):
            w.listings['c:ESPN'] = web.Listing(feeds, live=True)
            with patch.object(w.player, 'resolve_feed', return_value=('https://cdn.example/main.m3u8', {})), \
                 patch.object(w.player, 'merge_backup', return_value=(merged_url, {})), \
                 patch.object(w, 'register', return_value='/tok/p/abc.m3u8'):
                self.assertEqual(w.play({'channel': 'ESPN', 'i': '0'}).get('merged'), expected)

    def test_play_uses_the_matching_backup_when_the_selected_source_fails(self):
        w = self.make_web()
        primary = app.Feed('Primary', 'Home', side='home', url='https://a.example/main.m3u8', kind='direct')
        away = app.Feed('Away', 'Away', side='away', url='https://b.example/away.m3u8', kind='direct')
        backup = app.Feed('Backup', 'Home', side='home', url='https://c.example/backup.m3u8', kind='direct')
        listing = w.listings['c:ESPN'] = web.Listing([primary, away, backup])

        def resolve(feed):
            if feed is primary:
                raise OSError('Live source went offline')
            return feed.url, {}

        with patch.object(w.player, 'resolve_feed', side_effect=resolve), \
             patch.object(providers, 'public_url', return_value=True):
            result = w.play({'channel': 'ESPN', 'i': '0'})
        key = result['url'].rsplit('/', 1)[1].split('.')[0]
        self.assertEqual(w.proxied[key][0], backup.url)
        self.assertTrue(listing.failed(0))
        self.assertIn('Fallback: Backup', result['note'])

    def test_play_recovers_a_stalled_stream_with_a_matching_backup(self):
        w = self.make_web()
        feeds = [app.Feed('Home', 'Primary', side='home', url='https://a.example/main.m3u8', kind='direct'),
                 app.Feed('Away', 'Alternate', side='away', url='https://b.example/away.m3u8', kind='direct'),
                 app.Feed('Backup', 'Alternate', side='home', url='https://c.example/backup.m3u8', kind='direct')]
        w.listings['c:ESPN'] = web.Listing(feeds)
        with patch.object(w.player, 'resolve_feed', side_effect=lambda feed: (feed.url, {})) as resolve, \
             patch.object(providers, 'public_url', return_value=True):
            result = w.play({'channel': 'ESPN', 'i': '0', 'recover': '1'})
        resolve.assert_called_once_with(feeds[2])
        self.assertEqual(result['note'], 'Reconnected with Backup.')

    def test_phone_relay_continues_with_a_ppv_backup_when_primary_segments_fail(self):
        def wrapped(path):
            return '/api/hls?' + urllib.parse.urlencode({'url': 'https://fixture.example' + path})

        class Helper(http.server.BaseHTTPRequestHandler):
            newest = 5
            primary_down = False
            backup_segments = []

            def log_message(self, *args): pass

            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                path = urllib.parse.urlsplit(query['url'][0]).path
                if path.endswith('.m3u8'):
                    duration = 2 if path.startswith('/primary/') else 3
                    directory = path.rsplit('/', 1)[0]
                    playlist = ['#EXTM3U', f'#EXT-X-TARGETDURATION:{duration}', '#EXT-X-MEDIA-SEQUENCE:0']
                    playlist += [f'#EXTINF:{duration},\n{wrapped(f"{directory}/{n}.ts")}' for n in range(self.newest + 1)]
                    body = ('\n'.join(playlist) + '\n').encode()
                elif path.startswith('/primary/'):
                    if self.primary_down:
                        self.send_error(503)
                        return
                    body = b'\x47' + b'p' * 187
                else:
                    self.backup_segments.append(path)
                    body = b'\x47' + b'b' * 187
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        helper = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Helper)
        self.addCleanup(helper.server_close)
        threading.Thread(target=helper.serve_forever, daemon=True).start()
        self.addCleanup(helper.shutdown)
        base = f'http://127.0.0.1:{helper.server_port}'
        primary, backup = (app.Feed(name, 'Home', side='home', url=base + wrapped(f'/{name}/live.m3u8'), kind='ppv')
                           for name in ('primary', 'backup'))
        w = self.make_web()
        w.listings['c:ESPN'] = web.Listing([primary, backup])
        with patch.object(app, 'RESOLVER', base), \
             patch.object(w.player, 'resolve_feed', side_effect=lambda feed: (feed.url, {})), \
             patch.object(relay.Merged, 'start'):
            playback = w.play({'channel': 'ESPN', 'i': '0'})
            self.assertEqual(playback['note'], 'Backup: backup.')
            session = next(iter(w.player.relay.merged.values()))
            session.pump()
            key = playback['url'].rsplit('/', 1)[1].split('.')[0]
            initial, _ = w.proxy(key)
            Helper.primary_down = True
            Helper.newest = 8
            session.load(0)
            session.load(1)
            session.pump()
            playlist, _ = w.proxy(key)
            last = playlist.decode().splitlines()[-1]
            segment, mime = w.proxy(last.rsplit('/', 1)[1].split('.')[0])
        self.assertEqual((segment, mime), (b'\x47' + b'b' * 187, 'video/mp2t'))
        self.assertIn('/backup/6.ts', Helper.backup_segments)
        self.assertIn(b'#EXT-X-TARGETDURATION:3\n', initial)
        self.assertIn(b'#EXT-X-TARGETDURATION:3\n', playlist)


if __name__ == '__main__':
    unittest.main()
