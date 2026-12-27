"""Offline tests for pure-Python PPV decryption and Chrome-TLS fetching."""
from __future__ import annotations

import base64
import unittest
from unittest import mock

from sportscli import ppv


class RelayFetchTests(unittest.TestCase):
    def test_a_ppv_backup_is_fetched_with_a_browsers_handshake(self):
        from sportscli import relay
        embed = {'Referer': 'https://ppv.example/embed/x'}
        with mock.patch.object(ppv, 'available', return_value=True), mock.patch.object(ppv, 'fetch', return_value=b'x' * 10) as fetch, \
             mock.patch.object(relay, '_request', return_value=b'plain') as plain:
            self.assertEqual(relay._download('https://cdn.example/1.ts', headers=embed), b'x' * 10)
            self.assertEqual(relay._download('https://cdn.example/1.ts', headers=embed, limit=4, truncate=True), b'xxxx')
            plain.assert_not_called()
            self.assertEqual(relay._download('https://cdn.example/1.ts', headers={}), b'plain')
            self.assertEqual(fetch.call_count, 2)


class ConnectionPoolTests(unittest.TestCase):
    def test_a_connection_is_reused_from_another_thread_but_not_after_a_failure(self):
        import threading, types
        made = []
        class Session:
            closed = False
            def __init__(self): made.append(self)
            def close(self): self.closed = True
        module = types.ModuleType('requests'); module.Session = Session
        def borrow():
            with ppv._http_client(): pass
        with mock.patch.object(ppv, '_cffi_requests', module), mock.patch.object(ppv, '_SESSIONS', ppv.collections.deque()):
            for _ in range(2):
                thread = threading.Thread(target=borrow); thread.start(); thread.join()
            self.assertEqual(len(made), 1)
            with self.assertRaises(TimeoutError):
                with ppv._http_client(): raise TimeoutError()
            self.assertTrue(made[0].closed)
            borrow()
            self.assertEqual(len(made), 2)


class PpvCryptoTests(unittest.TestCase):
    def test_chacha20_rfc8439_vector(self):
        # RFC 8439 Section 2.4.2 test vector (counter = 1).
        key = bytes(range(32))
        nonce = bytes.fromhex('000000000000004a00000000')
        plaintext = (
            b"Ladies and Gentlemen of the class of '99: If I could offer you "
            b'only one tip for the future, sunscreen would be it.'
        )
        expected = bytes.fromhex(
            '6e2e359a2568f98041ba0728dd0d6981'
            'e97e7aec1d4360c20a27afccfd9fae0b'
            'f91b65c5524733ab8f593dabcd62b357'
            '1639d624e65152ab8f530c359f0861d8'
            '07ca0dbf500d6a6156a38e088a22b65e'
            '52bc514d16ccf806818ce91ab7793736'
            '5af90bbf74a35be6b40b8eedf2785e42'
            '874d'
        )
        self.assertEqual(ppv.chacha20_decrypt(key, nonce, plaintext, counter=1), expected)
        self.assertEqual(ppv.chacha20_decrypt(key, nonce, expected, counter=1), plaintext)

    def test_encode_fetch_body(self):
        self.assertEqual(
            ppv.encode_fetch_body('nfl/2026-12-20/nyj-ari'),
            b'\x0a\x16nfl/2026-12-20/nyj-ari',
        )

    def test_decrypt_stream_url_roundtrip(self):
        island = 'EPSTEINXThsdAGDMBsOSUCChbymzcjEP'
        nonce = b'\x01' * 12
        slug = 'testteam_fox'
        expected = f'https://edge.example.com/secure/token123/1/2/{slug}/index.m3u8'
        ct = ppv.chacha20_decrypt(island.encode('ascii'), nonce, expected.encode('ascii'), counter=1)
        b64 = base64.b64encode(nonce + ct)
        shifted = bytes(((b - 33 + 23) % 94) + 33 if 33 <= b <= 126 else b for b in b64)
        body = (
            b'\x0a' + bytes([len(shifted)]) + shifted
            if len(shifted) < 128
            else b'\x0a' + ppv._encode_varint(len(shifted)) + shifted
        )
        body += b'\x12' + ppv._encode_varint(len(slug)) + slug.encode('utf-8')
        self.assertEqual(ppv.decrypt_stream_url(island, body), expected)

    def test_is_ppv_headers(self):
        self.assertTrue(ppv.is_ppv_headers({'Referer': 'https://streamer.st/embed/nfl-network'}))
        self.assertTrue(ppv.is_ppv_headers({'referer': 'https://taifood-blog.asia/embed/foo'}))
        self.assertFalse(ppv.is_ppv_headers({'Referer': 'https://example.com/watch'}))
        self.assertFalse(ppv.is_ppv_headers(None))

    def test_resolve_embed_rejects_private_url(self):
        with self.assertRaises(ValueError):
            ppv.resolve_embed('http://127.0.0.1:8080/embed/test')

    def test_fetch_rejects_private_redirect(self):
        fake_response = mock.Mock()
        fake_response.status_code = 302
        fake_response.headers = {'location': 'http://127.0.0.1/secret'}
        fake_client = mock.Mock()
        fake_client.get.return_value = fake_response
        with mock.patch.object(ppv, '_cffi_requests', fake_client), \
             mock.patch.object(ppv.providers, 'public_url', side_effect=lambda url, **kw: url.startswith('https://public.')):
            with self.assertRaises(ValueError):
                ppv.fetch('https://public.example/stream.m3u8', {'Referer': 'https://streamer.st/embed/a'})

    def test_unwrap_truncated_png_ts_segment(self):
        header = b'\x89PNG\r\n\x1a\n' + b'\x00' * 20
        ts = b''.join(b'\x47' + bytes([i]) * 187 for i in range(4))
        self.assertEqual(ppv.unwrap_segment(header + ts), ts)


if __name__ == '__main__':
    unittest.main()
