import re
import unittest
from unittest.mock import patch

from sportscli import live_rewind, merge, relay


class RewindBufferTest(unittest.TestCase):
    def test_byte_eviction_keeps_newest_entries_and_published_segments(self):
        store = live_rewind.RewindBuffer(max_bytes=5)
        try:
            self.assertTrue(store.add(0, '0', 2, False, b'aa'))
            self.assertTrue(store.add(1, '1', 2, False, b'bbb'))
            self.assertTrue(store.add(2, '2', 2, False, b'cc'))
            self.assertEqual(store.segment('2'), b'cc')
            with self.assertRaises(ValueError):
                store.segment('0')
            playlist = store.playlist(lambda key: '/m/s/' + key + '.ts', 'oldest')
            self.assertIn('#EXT-X-MEDIA-SEQUENCE:1', playlist)
            self.assertIn('/m/s/2.ts', playlist)
        finally:
            store.close()

    def test_age_eviction_is_deterministic(self):
        clock = [100.0]
        with patch.object(live_rewind.time, 'monotonic', side_effect=lambda: clock[0]):
            store = live_rewind.RewindBuffer(max_age=10)
            try:
                self.assertTrue(store.add(0, '0', 2, False, b'old'))
                clock[0] = 111.0
                self.assertTrue(store.add(1, '1', 2, False, b'new'))
                with self.assertRaises(ValueError):
                    store.segment('0')
                self.assertEqual(store.segment('1'), b'new')
            finally:
                store.close()

    def test_duration_limit_keeps_only_the_recent_video_and_counts_evicted_discontinuities(self):
        store = live_rewind.RewindBuffer(max_age=5)
        try:
            self.assertTrue(store.add(0, '0', 2, True, b'first'))
            self.assertTrue(store.add(1, '1', 2, False, b'next'))
            self.assertTrue(store.add(2, '2', 2, False, b'newest'))
            playlist = store.playlist(lambda key: f'/{key}.ts')
            self.assertIn('#EXT-X-DISCONTINUITY-SEQUENCE:1', playlist)
            self.assertIn('#EXT-X-MEDIA-SEQUENCE:1', playlist)
            self.assertNotIn('/0.ts', playlist)
        finally:
            store.close()

    def test_rewind_playlist_starts_thirty_seconds_behind_and_oldest_starts_first(self):
        store = live_rewind.RewindBuffer()
        try:
            for n in range(20):
                self.assertTrue(store.add(n, str(n), 2, False, b'x'))
            recent = store.playlist(lambda key: '/m/s/' + key + '.ts', 'rewind')
            oldest = store.playlist(lambda key: '/m/s/' + key + '.ts', 'oldest')
            self.assertIn('#EXT-X-START:TIME-OFFSET=-30.000,PRECISE=YES', recent)
            self.assertEqual(re.search(r'#EXT-X-MEDIA-SEQUENCE:(\d+)', recent).group(1), '0')
            self.assertEqual(re.search(r'#EXT-X-MEDIA-SEQUENCE:(\d+)', oldest).group(1), '0')
        finally:
            store.close()


class RelayRewindTest(unittest.TestCase):
    def test_rewind_routes_same_segment_ids_and_release_isolated_session(self):
        server = relay.Relay()
        try:
            session = relay.Merged(server, 'history', [('https://example/a.m3u8', {})])
            other = relay.Merged(server, 'other', [('https://example/b.m3u8', {})])
            session.sources[0]['playlist'] = merge.parse_media(
                '#EXTM3U\n#EXTINF:2,\na.ts\n', 'https://example/a.m3u8')
            other.sources[0]['playlist'] = session.sources[0]['playlist']
            session.timeline.commit(0, merge.Segment(6, 'https://example/a.ts', 2), False, '6')
            session.cache['6'] = b'prefetched'
            session.cache_bytes = len(session.cache['6'])
            with server.lock:
                server.merged[session.sid] = session
                server.merged[other.sid] = other
            url = server.base + '/m/history.m3u8'
            other_url = server.base + '/m/other.m3u8'
            with patch.object(session, 'start'):
                self.assertTrue(server.enable_rewind(url))
            with patch.object(other, 'start'):
                self.assertTrue(server.enable_rewind(other_url))
            self.assertTrue(session.rewind.add(7, '7', 2, False, b'segment'))
            self.assertEqual(session.rewind.segment('6'), b'prefetched')
            manifest, kind = server.get('/m/history/rewind.m3u8')
            self.assertEqual(kind, 'application/vnd.apple.mpegurl')
            self.assertIn('/m/history/7.ts', manifest.decode())
            self.assertEqual(server.get('/m/history/7.ts')[0], b'segment')
            self.assertTrue(server.discard_merged(url))
            self.assertFalse(server.discard_merged(url))
            self.assertIsNone(session.rewind)
            self.assertIsNotNone(other.rewind)
        finally:
            server.close()


if __name__ == '__main__':
    unittest.main()
