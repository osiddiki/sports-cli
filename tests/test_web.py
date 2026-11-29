import gzip
import http.client
import threading
import unittest
from collections import OrderedDict
from unittest.mock import patch

from sportscli import app, web


def bare_web():
    server = object.__new__(web.Web)
    server.token, server.lock, server.proxied = 'secret', threading.Lock(), OrderedDict()
    return server


class RewriteTests(unittest.TestCase):
    def test_full_proxy_keeps_recently_requested_playlist(self):
        server = bare_web()
        playlist, kind = b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n', 'application/vnd.apple.mpegurl'
        with patch.object(web, 'PROXY_LIMIT', 2), patch.object(web.relay, '_download', return_value=playlist):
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
        lines = server.rewrite(text, 'https://cdn.example/live/main.m3u8', headers).decode().splitlines()
        links = [line for line in lines if line.startswith('/secret/p/')]
        self.assertTrue(links[0].endswith('.ts'))
        self.assertTrue(links[1].endswith('.m3u8'))
        self.assertRegex(lines[1], r'URI="/secret/p/[0-9a-f]{32}\.ts"')
        targets = {url for url, saved in server.proxied.values() if saved == headers}
        self.assertEqual(targets, {'https://cdn.example/live/key.bin', 'https://cdn.example/live/seg1.ts',
                                   'https://cdn.example/live/low/index.m3u8?token=1'})


class ListingTests(unittest.TestCase):
    def test_phone_backups_prefer_resolution_when_speed_has_the_same_headroom(self):
        feeds = [app.Feed('S', f'Source {i}', side=side, url=f'https://example.com/{i}', kind='direct')
                 for i, side in enumerate(('home', 'home', 'home', 'home', 'away'))]
        listing = web.Listing(feeds)
        listing.checks = {1: ('OK', 540, 3.0), 2: ('OK', 1080, 2.2), 3: ('OK', 2160, .9), 4: ('OK', 2160, 4.0)}
        self.assertEqual(bare_web().backups(listing, 0), [2, 1])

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


class PhoneHTTPTests(unittest.TestCase):
    def test_channel_directory_is_smaller_for_clients_that_accept_gzip(self):
        channels = [{'name': f'Fixture channel {i}', 'featured': False, 'count': 1} for i in range(200)]
        with patch.object(web, 'addresses', return_value=['127.0.0.1']), \
             patch.object(web.Web, 'channel_list', return_value=channels):
            server, state, _ = web.start({'web_token': 'fixture'}, '127.0.0.1', 0)
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            worker.start()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                try:
                    connection.request('GET', '/fixture/api/channels', headers={'Accept-Encoding': 'gzip;q=0'})
                    plain = connection.getresponse()
                    self.assertEqual(plain.status, 200)
                    self.assertIsNone(plain.getheader('Content-Encoding'))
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


if __name__ == '__main__':
    unittest.main()
