import concurrent.futures
import re
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest.mock import patch

from sportscli import app as nba, merge, relay


def playlist(prefix, first, last, *, pdt=None, target=2):
    lines = ['#EXTM3U', f'#EXT-X-TARGETDURATION:{target}', f'#EXT-X-MEDIA-SEQUENCE:{first}']
    for n in range(first, last + 1):
        if pdt is not None: lines.append(f'#EXT-X-PROGRAM-DATE-TIME:2026-10-29T20:00:{pdt + 2 * n:02d}Z')
        lines += [f'#EXTINF:{target}.0,', f'{prefix}{n:03d}.ts']
    return merge.parse_media('\n'.join(lines) + '\n', 'https://example.com/live/index.m3u8')


def ts_with_pts(pts):
    p = bytes([0x21 | ((pts >> 29) & 0x0e), (pts >> 22) & 0xff, 0x01 | ((pts >> 14) & 0xfe),
               (pts >> 7) & 0xff, 0x01 | ((pts << 1) & 0xfe)])
    pes = b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + p
    return b'\x47\x41\x00\x10' + pes + b'\xff' * (184 - len(pes))


def ts_with_pts_dts_pcr(pts, dts, pcr):
    pcr_bytes = bytes([
        (pcr >> 25) & 0xff, (pcr >> 17) & 0xff, (pcr >> 9) & 0xff,
        (pcr >> 1) & 0xff, ((pcr & 1) << 7) | 0x7e, 0,
    ])
    af = bytes([7, 0x10]) + pcr_bytes
    pes = (b'\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a'
           + merge._encode_pes_ts(pts, 3) + merge._encode_pes_ts(dts, 1))
    packet = b'\x47\x41\x00\x30' + af + pes
    return packet + b'\xff' * (188 - len(packet))


def ts_pes(pid, stream_id, pts):
    """One transport packet that starts a PES for `stream_id` on `pid` with this PTS."""
    pes = bytes([0, 0, 1, stream_id, 0, 0, 0x80, 0x80, 5]) + merge._encode_pes_ts(pts, 2)
    return bytes([0x47, 0x40 | (pid >> 8), pid & 0xff, 0x10]) + pes + b'\xff' * (184 - len(pes))


class MergeTest(unittest.TestCase):
    def test_parses_media_playlists_and_rejects_features_it_cannot_splice(self):
        parsed = playlist('a_', 10, 12)
        self.assertEqual([s.seq for s in parsed.segments], [10, 11, 12])
        self.assertEqual(parsed.segments[0].url, 'https://example.com/live/a_010.ts')
        for tag in ('#EXT-X-BYTERANGE:10@0', '#EXT-X-STREAM-INF:BANDWIDTH=1'):
            with self.assertRaises(merge.Unsupported):
                merge.parse_media(f'#EXTM3U\n{tag}\n#EXTINF:2,\na.ts\n', 'https://example.com/')
        self.assertEqual(len(merge.parse_media('#EXTM3U\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:2,\na.ts\n',
                                               'https://example.com/').segments), 1)

    def test_master_playlist_picks_highest_bandwidth_and_rejects_separate_audio(self):
        master = ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nlow.m3u8\n'
                  '#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,mp4a.40.2"\nhigh.m3u8\n')
        self.assertEqual(merge.variant_url(master, 'https://example.com/x/master.m3u8'),
                         'https://example.com/x/high.m3u8')
        self.assertIsNone(merge.variant_url('#EXTM3U\n#EXTINF:2,\na.ts\n', 'https://example.com/'))
        with self.assertRaises(merge.Unsupported):
            merge.variant_url('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8"\n' + master[8:],
                              'https://example.com/')
        multi = ('#EXTM3U\n'
                 '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=960x540\n540p.m3u8\n'
                 '#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720\n720p.m3u8\n'
                 '#EXT-X-STREAM-INF:BANDWIDTH=5200000,RESOLUTION=1920x1080\n1080p.m3u8\n')
        self.assertEqual(merge.variant_url(multi, 'https://example.com/x/master.m3u8', target_height=720),
                         'https://example.com/x/720p.m3u8')
        self.assertEqual(merge.variant_url(multi, 'https://example.com/x/master.m3u8', target_height=1080),
                         'https://example.com/x/1080p.m3u8')

    def test_timeline_starts_near_live_edge_and_continues_by_sequence(self):
        timeline = merge.Timeline()
        plan = timeline.plan(0, playlist('a_', 0, 9))
        self.assertEqual([s.seq for s, _ in plan], [7, 8, 9])
        for segment, discontinuity in plan: timeline.commit(0, segment, discontinuity, str(segment.seq))
        self.assertEqual([s.seq for s, _ in timeline.plan(0, playlist('a_', 5, 11))], [10, 11])

    def test_switch_continues_after_a_matching_segment_name_without_discontinuity(self):
        timeline = merge.Timeline()
        for segment, flag in timeline.plan(0, playlist('a_', 0, 5)): timeline.commit(0, segment, flag, segment.name)
        rehosted = merge.parse_media('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:900\n' +
                                     ''.join(f'#EXTINF:2,\nhttps://cdn2.example/a_{n:03d}.ts\n' for n in range(3, 8)),
                                     'https://cdn2.example/')
        plan = timeline.plan(1, rehosted)
        self.assertEqual([(s.name, flag) for s, flag in plan], [('a_006.ts', False), ('a_007.ts', False)])

    def test_switch_uses_program_date_time_when_both_sources_have_it(self):
        timeline = merge.Timeline()
        for segment, flag in timeline.plan(0, playlist('a_', 0, 5, pdt=0)): timeline.commit(0, segment, flag, segment.name)
        plan = timeline.plan(1, playlist('seg-', 0, 8, pdt=0))
        self.assertEqual(plan[0][0].name, 'seg-006.ts')
        self.assertTrue(plan[0][1])

    def test_render_marks_discontinuities_and_tracks_the_sequence(self):
        timeline = merge.Timeline(window=3, keep=4)
        for n in range(6):
            timeline.commit(0, merge.Segment(n, f'https://e/{n}.ts', 2.0), n == 3, f'k{n}')
        text = timeline.render(lambda key: f'http://127.0.0.1/m/s/{key}.ts')
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:3', text)
        self.assertIn('#EXT-X-DISCONTINUITY-SEQUENCE:0\n#EXT-X-DISCONTINUITY\n#EXTINF:2.000,\nhttp://127.0.0.1/m/s/k3.ts', text)
        timeline.commit(0, merge.Segment(6, 'https://e/6.ts', 2.0), False, 'k6')
        self.assertIn('#EXT-X-DISCONTINUITY-SEQUENCE:1', timeline.render(lambda key: key))

    def test_timestamps_realign_and_wait_for_unpublished_media(self):
        self.assertEqual(merge.first_pts(ts_with_pts(123456)), 123456)
        self.assertAlmostEqual(merge.pts_seconds(5, (1 << 33) - 90000 + 5), 1.0)
        segments = playlist('seg-', 0, 9).segments
        # Segment 5 starts at 10 s; the player has already played up to 14 s.
        self.assertEqual(merge.realign(segments, 5, 10 * 90000, 14 * 90000), 7)
        self.assertEqual(merge.realign(segments, 5, 10 * 90000, 30 * 90000), len(segments))

    def test_relay_merged_session_fails_over_to_backup(self):
        server = relay.Relay()
        state = {'dead': False, 'newest': 6}
        def fetch(url, *args, **kwargs):
            if 'primary' in url:
                if state['dead']: raise relay.urllib.error.URLError('down')
                if url.endswith('.m3u8'): return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                           [f'#EXTINF:2,\na_{n:03d}.ts' for n in range(state['newest'] + 1)]) + '\n').encode()
                return ts_with_pts(int(url[-6:-3]) * 180000)
            if url.endswith('.m3u8'): return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                       [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(12)]) + '\n').encode()
            return ts_with_pts(int(url[-6:-3]) * 180000)
        try:
            with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
                url, usable = server.add_merged([('https://primary.example/live.m3u8', {}),
                                                 ('https://backup.example/live.m3u8', {})])
                session = next(iter(server.merged.values()))
                self.assertEqual(usable, 2)
                session.pump()
                self.assertEqual([e[1] for e in session.timeline.entries], ['0', '1', '2'])
                state['dead'] = True
                for source in range(2):
                    try: session.load(source)
                    except relay.urllib.error.URLError: session.sources[source]['failures'] += 1
                session.sources[0]['failures'] = 2
                self.assertTrue(session.switch('test'))
                committed = []
                original = session.timeline.commit
                session.timeline.commit = lambda i, seg, *a: (committed.append(seg.name), original(i, seg, *a))
                session.pump()
                # The primary played through 14 s; timestamps resume exactly there, not at the backup's edge.
                self.assertEqual(committed, ['seg-007.ts', 'seg-008.ts', 'seg-009.ts'])
                manifest, kind = server.get('/' + url.split('/', 3)[-1])
            self.assertIn(b'#EXT-X-DISCONTINUITY', manifest)
            self.assertEqual(kind, 'application/vnd.apple.mpegurl')
        finally:
            server.close()

    def test_relay_follows_a_mirror_when_the_active_source_segments_fail(self):
        server = relay.Relay()
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'): return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                       [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(8)]) + '\n').encode()
            # The primary's playlist keeps advancing while its segments time out.
            if 'primary' in url: raise TimeoutError('segment timed out')
            return ts_with_pts(int(url[-6:-3]) * 180000)
        try:
            with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
                server.add_merged([('https://primary.example/live.m3u8', {}), ('https://mirror.example/live.m3u8', {})])
                session = next(iter(server.merged.values()))
                committed = []
                original = session.timeline.commit
                session.timeline.commit = lambda i, seg, *a: (committed.append(seg.name), original(i, seg, *a))
                session.pump()
                self.assertEqual(session.active, 1)
                session.pump()
            self.assertEqual(committed, ['seg-005.ts', 'seg-006.ts', 'seg-007.ts'])
        finally:
            server.close()

    def test_relay_does_not_wait_for_a_hung_backup_playlist(self):
        server = relay.Relay()
        hung, release = relay.threading.Event(), relay.threading.Event()
        def fetch(url, *args, **kwargs):
            if 'backup' in url and hung.is_set(): release.wait(30)
            return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                              [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(8)]) + '\n').encode()
        try:
            with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
                server.add_merged([('https://primary.example/live.m3u8', {}), ('https://backup.example/live.m3u8', {})])
                session = next(iter(server.merged.values()))
                hung.set()
                started = relay.time.monotonic()
                session.refresh()
                self.assertLess(relay.time.monotonic() - started, 1)
                self.assertTrue(session.healthy(0))
        finally:
            release.set(); server.close()


    def merged(self, fetch, server):
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}), ('https://backup.example/live.m3u8', {})])
        return next(iter(server.merged.values()))

    def test_relay_leaves_a_source_whose_segments_arrive_slower_than_real_time(self):
        server = relay.Relay()
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'): return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:1', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                       [f'#EXTINF:0.1,\nseg-{n:03d}.ts' for n in range(12)]) + '\n').encode()
            # The primary's playlist keeps advancing, but 0.3 s of segments fetched together take 0.5 s to arrive.
            if 'primary' in url: relay.time.sleep(.5)
            return ts_with_pts(int(url[-6:-3]) * 9000)
        try:
            session = self.merged(fetch, server)
            committed = []
            original = session.timeline.commit
            session.timeline.commit = lambda i, seg, *a: (committed.append((i, seg.name)), original(i, seg, *a))
            with patch.object(relay, '_download', side_effect=fetch):
                session.pump(); session.steer()
                self.assertEqual(session.active, 1)
                session.pump()
            self.assertEqual([name for _, name in committed], [f'seg-{n:03d}.ts' for n in range(9, 12)])
            self.assertEqual({source for source, _ in committed}, {0})
        finally:
            server.close()

    def shared_clock_session(self, server, state, backup_offset):
        def fetch(url, *args, **kwargs):
            if 'primary' in url and state['down']: raise relay.urllib.error.URLError('down')
            name = 'a' if 'primary' in url else 'b'
            if url.endswith('.m3u8'):
                lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:2', f'#EXT-X-MEDIA-SEQUENCE:{state["newest"] - 7}']
                for n in range(state['newest'] - 7, state['newest'] + 1):
                    if state.get('dates'):
                        lines.append(f'#EXT-X-PROGRAM-DATE-TIME:2026-10-29T20:00:{2 * n:02d}Z')
                    lines.extend(['#EXTINF:2,', f'{name}{n:03d}.ts'])
                return ('\n'.join(lines) + '\n').encode()
            if name == 'a' and state.get('segments_down'): raise OSError('segment unavailable')
            return ts_with_pts(int(url[-6:-3]) * 180000 + (backup_offset if name == 'b' else 0))
        return fetch

    @staticmethod
    def reload(session):
        for index in range(len(session.sources)):
            try: session.load(index)
            except relay.urllib.error.URLError: session.sources[index]['failures'] += 1

    def drive_blip(self, backup_offset):
        """Primary goes down, playback moves to the backup, primary comes back and stays up."""
        server = relay.Relay()
        state = {'down': False, 'newest': 10}
        fetch = self.shared_clock_session(server, state, backup_offset)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        committed = []
        original = session.timeline.commit
        session.timeline.commit = lambda i, seg, *a: (committed.append(seg.name), original(i, seg, *a))
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            state['down'] = True; state['newest'] += 2
            self.reload(session); self.reload(session)
            session.steer(); session.pump()
            state['down'] = False; state['newest'] += 2
            self.reload(session); session.steer(); session.pump()
        server.close()
        return session, committed

    def test_relay_returns_to_the_chosen_source_once_it_is_steady_again(self):
        session, committed = self.drive_blip(backup_offset=0)
        self.assertEqual(session.active, 0)
        # Timestamps line up, so each moment arrives once and in order across both switches.
        self.assertEqual([int(name[1:4]) for name in committed], list(range(8, 8 + len(committed))))
        self.assertIn('b', ''.join(name[0] for name in committed))
        self.assertEqual(committed[-1][0], 'a')

    def test_a_backup_not_reloaded_during_a_slow_download_still_takes_over(self):
        server = relay.Relay()
        state = {'slow': False, 'newest': 8}
        def fetch(url, *args, **kwargs):
            name = 'a' if 'primary' in url else 'b'
            if url.endswith('.m3u8'): return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:6', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                       [f'#EXTINF:6,\n{name}{n:03d}.ts' for n in range(state['newest'])]) + '\n').encode()
            if name == 'a' and state['slow']: raise TimeoutError('segment timed out')
            return ts_with_pts(int(url[-6:-3]) * 540000)
        try:
            session = self.merged(fetch, server)
            with patch.object(relay, '_download', side_effect=fetch):
                session.pump()
                # Downloads on the primary held up the backup's playlist reloads for 30 s; it was live when last seen.
                backup = session.sources[1]
                backup['advanced'] -= 30
                if backup.get('checked') is not None: backup['checked'] -= 30
                state['slow'] = True; state['newest'] += 2
                session.load(0)
                session.pump()
            self.assertEqual(session.active, 1)
        finally:
            server.close()

    def test_relay_stays_on_a_backup_whose_clock_differs_from_the_chosen_source(self):
        # Another encoder: returning could repeat or skip a few seconds, so the relay keeps the backup.
        session, _ = self.drive_blip(backup_offset=500 * 90000)
        self.assertEqual(session.active, 1)

    def test_relay_stays_on_a_different_encoder_backup_when_the_primary_recovers(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10, 'dates': True}
        fetch = self.shared_clock_session(server, state, backup_offset=500 * 90000)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            state.update(down=True, newest=12)
            self.reload(session); self.reload(session)
            session.pump(session.steer())
            self.assertEqual((session.active, session.timeline.last.name), (1, 'b012.ts'))
            state.update(down=False, newest=14)
            session.sources[0]['lagging'] = relay.time.monotonic()
            self.reload(session)
            session.sources[0]['up'] = relay.time.monotonic() - 1000
            session.last_switch = relay.time.monotonic() - 1000
            self.assertIsNone(session.steer())
            self.assertEqual(session.active, 1)
            session.pump()
        self.assertEqual(session.timeline.last_source, 1)

    def test_relay_returns_by_shared_segment_name_without_discontinuity(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10}
        def fetch(url, *args, **kwargs):
            if 'primary' in url and state['down']: raise relay.urllib.error.URLError('down')
            if url.endswith('.m3u8'):
                lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:2', f'#EXT-X-MEDIA-SEQUENCE:{state["newest"] - 7}']
                for n in range(state['newest'] - 7, state['newest'] + 1):
                    lines.extend(['#EXTINF:2,', f'seg-{n:03d}.ts'])
                return ('\n'.join(lines) + '\n').encode()
            return ts_with_pts(int(url[-6:-3]) * 180000)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            state.update(down=True, newest=12)
            self.reload(session); self.reload(session)
            session.pump(session.steer())
            self.assertEqual((session.active, session.timeline.last.name), (1, 'seg-012.ts'))
            state.update(down=False, newest=14)
            session.sources[0]['lagging'] = relay.time.monotonic()
            self.reload(session)
            session.pump(session.steer())
            self.assertEqual((session.active, session.timeline.last.name), (0, 'seg-014.ts'))
            self.assertIsNone(session.sources[0]['lagging'])
            self.assertFalse(session.timeline.entries[-1][3])
            self.assertFalse(session.timeline.entries[-2][3])

    def test_a_lower_quality_different_encoder_backup_is_still_kept_after_failover(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10}
        fetch = self.shared_clock_session(server, state, backup_offset=500 * 90000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}),
                               ('https://backup.example/live.m3u8', {})], heights=[1080, 540])
        session = next(iter(server.merged.values()))
        session.RETURN_AFTER = 0
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            state.update(down=True, newest=11)
            self.reload(session); self.reload(session)
            session.pump(session.steer())
            self.assertEqual(session.active, 1)
            self.assertIn(1, session.clock_offset)
            state.update(down=False, newest=15)
            session.sources[0]['lagging'] = relay.time.monotonic()
            self.reload(session)
            session.sources[0]['up'] = relay.time.monotonic() - 1000
            session.last_switch = relay.time.monotonic() - 1000
            self.assertIsNone(session.steer())
            self.assertEqual(session.active, 1)

    def test_prepare_syncs_backup_master_playlist_variant_to_primary_height(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url == 'https://primary.example/master.m3u8':
                return b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720\n720p.m3u8\n'
            if url == 'https://backup.example/master.m3u8':
                return (b'#EXTM3U\n'
                        b'#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720\n720p.m3u8\n'
                        b'#EXT-X-STREAM-INF:BANDWIDTH=5200000,RESOLUTION=1920x1080\n1080p.m3u8\n')
            return b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:2,\nseg0.ts\n'
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            _, usable = server.add_merged([('https://primary.example/master.m3u8', {}),
                                           ('https://backup.example/master.m3u8', {})])
        session = next(iter(server.merged.values()))
        self.assertEqual(usable, 2)
        self.assertEqual(session.sources[0]['height'], 720)
        self.assertEqual(session.sources[1]['height'], 720)
        self.assertEqual(session.sources[1]['media'], 'https://backup.example/720p.m3u8')

    def test_relay_returns_from_lagging_primary_on_shared_pts_clock_without_cooldown_wait(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10}
        fetch = self.shared_clock_session(server, state, backup_offset=0)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            state.update(down=True, newest=12)
            self.reload(session); self.reload(session)
            session.pump(session.steer())
            self.assertEqual((session.active, session.timeline.last.name), (1, 'b012.ts'))
            state.update(down=False, newest=14)
            # Mark primary as previously lagging (within 5-minute cooldown).
            session.sources[0]['lagging'] = relay.time.monotonic()
            self.reload(session)
            session.pump(session.steer())
            self.assertEqual((session.active, session.timeline.last.name), (0, 'a014.ts'))
            self.assertIsNone(session.sources[0]['lagging'])

    def test_relay_returns_to_the_chosen_source_at_most_once_then_stays_on_the_backup(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10}
        fetch = self.shared_clock_session(server, state, backup_offset=0)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        session.aligned.add(1)  # the background comparison found one clock
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump()
            session.sources[0]['pace'] = [1.6]
            session.steer(); self.assertEqual(session.active, 1)
            session.pump()
            self.assertIn(1, session.exact)
            state['newest'] += 2
            self.reload(session); self.reload(session)
            session.sources[0]['up'] = relay.time.monotonic() - 1000
            session.last_switch = relay.time.monotonic() - 1000
            session.pump(session.steer())
            self.assertEqual((session.active, session.returns), (0, 1))
            session.moves = []  # those switches were long ago too
            session.sources[0]['pace'] = [1.6]
            session.steer(); self.assertEqual(session.active, 1)
            session.pump()
            state['newest'] += 2
            self.reload(session); self.reload(session)
            session.sources[0]['up'] = relay.time.monotonic() - 1000
            session.last_switch = relay.time.monotonic() - 1000
            self.assertIsNone(session.steer())
            self.assertEqual((session.active, session.returns), (1, 1))

    def test_relay_does_not_oscillate_between_different_encoders_after_failover(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 10}
        fetch = self.shared_clock_session(server, state, backup_offset=500 * 90000)
        session = self.merged(fetch, server)
        session.RETURN_AFTER = 0
        active = []
        with patch.object(relay, '_download', side_effect=fetch):
            session.pump(); active.append(session.active)
            for _ in range(3):
                state.update(down=True, newest=state['newest'] + 2)
                self.reload(session); self.reload(session)
                session.pump(session.steer()); active.append(session.active)
                state.update(down=False, newest=state['newest'] + 2)
                self.reload(session); self.reload(session)
                session.sources[0]['up'] = relay.time.monotonic() - 1000
                session.last_switch = relay.time.monotonic() - 1000
                session.pump(session.steer()); active.append(session.active)
        self.assertEqual(active, [0, 1, 1, 1, 1, 1, 1])

    def test_pump_prefetches_planned_segments_in_parallel_and_commits_in_order(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(8)]) + '\n').encode()
            relay.time.sleep(0.25)
            return ts_with_pts(int(url[-6:-3]) * 180000)
        session = self.merged(fetch, server)
        committed = []
        original = session.timeline.commit
        session.timeline.commit = lambda i, seg, *a: (committed.append(seg.name), original(i, seg, *a))
        with patch.object(relay, '_download', side_effect=fetch):
            started = relay.time.monotonic()
            session.pump()
            elapsed = relay.time.monotonic() - started
        self.assertLess(elapsed, 0.55)
        self.assertEqual(committed, ['seg-005.ts', 'seg-006.ts', 'seg-007.ts'])

    def test_steer_switches_preemptively_on_severe_slowdown_or_tight_headroom(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        fetch = self.shared_clock_session(server, {'down': False, 'newest': 10}, backup_offset=0)
        session = self.merged(fetch, server)
        session.aligned.add(1)  # the background comparison found one clock
        session.sources[0]['pace'] = [1.6]
        session.steer()
        self.assertEqual(session.active, 1)
        session.active = 0
        session.sources[0]['pace'] = [0.95, 0.92]
        session.sources[1]['lagging'] = None
        session.steer()
        self.assertEqual(session.active, 1)

    def test_hedged_fetch_races_mirror_when_primary_hangs(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(8)]) + '\n').encode()
            if 'primary' in url:
                relay.time.sleep(3.0)
            else:
                relay.time.sleep(0.05)
            return ts_with_pts(int(url[-6:-3]) * 180000)
        session = self.merged(fetch, server)
        committed = []
        original = session.timeline.commit
        session.timeline.commit = lambda i, seg, *a: (committed.append((i, seg.name)), original(i, seg, *a))
        with patch.object(relay, '_download', side_effect=fetch), \
                patch.object(relay.Merged, 'HEDGE_MIN', 0.15), \
                patch.object(relay.Merged, 'HEDGE_MAX', 0.25):
            started = relay.time.monotonic()
            session.pump()
            elapsed = relay.time.monotonic() - started
        self.assertLess(elapsed, 0.6)
        self.assertEqual(session.active, 1)
        self.assertEqual(committed[0][1], 'seg-005.ts')

    def test_speculative_backup_takes_over_mid_hang_for_different_name_backup(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'hang': False, 'newest': 10}
        def fetch(url, *args, **kwargs):
            name = 'a' if 'primary' in url else 'b'
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\n{name}{n:03d}.ts' for n in range(state['newest'])]) + '\n').encode()
            if name == 'a' and state['hang']:
                relay.time.sleep(3.0)
            return ts_with_pts(int(url[-6:-3]) * 180000)
        session = self.merged(fetch, server)
        with patch.object(relay, '_download', side_effect=fetch), \
                patch.object(relay.Merged, 'HEDGE_MIN', 0.15), \
                patch.object(relay.Merged, 'HEDGE_MAX', 0.25):
            session.pump()
            session.aligned.add(1)  # the background comparison found one clock
            state.update(hang=True, newest=11)
            self.reload(session)
            started = relay.time.monotonic()
            session.pump()
            elapsed = relay.time.monotonic() - started
        self.assertLess(elapsed, 0.8)
        self.assertEqual(session.active, 1)
        self.assertEqual(session.timeline.last.name, 'b010.ts')

class BackupSelectionTest(unittest.TestCase):
    def make_app(self):
        app = nba.App.__new__(nba.App)
        app.dual_stream, app.feed_context = True, 'live'
        app.hidden_feeds, app.manual_status, app.auto_checks, app.stream_notes = set(), {}, {}, {}
        app.auto_speeds, app.auto_heights = {}, {}
        return app

    def test_backups_keep_the_broadcast_side_and_prefer_reachable_sources(self):
        app = self.make_app()
        feed = lambda source, side, kind='direct': nba.Feed(source, source, side, 'u-' + source, kind)
        chosen = feed('A', 'home')
        away, unknown, ok_home, web = feed('B', 'away'), feed('C', 'unknown'), feed('D', 'home'), feed('E', 'home', 'web')
        app.feeds = [chosen, away, unknown, ok_home, web]
        app.auto_checks = {id(ok_home): 'OK'}
        self.assertEqual(app.backup_candidates(chosen), [ok_home, unknown])
        ppv, other_home = feed('F', 'home', 'ppv'), feed('G', 'home')
        app.feeds = [chosen, ppv, other_home]
        self.assertEqual(app.backup_candidates(chosen), [other_home, ppv])
        # A PPV source gets backups too, so a stalled resolver stream can fail over.
        self.assertEqual(app.backup_candidates(ppv), [chosen, other_home])
        app.feeds = [chosen, away, unknown, ok_home, web]
        app.dual_stream = False
        self.assertEqual(app.backup_candidates(chosen), [])
        app.dual_stream, app.feed_context = True, 'replay'
        self.assertEqual(app.backup_candidates(chosen), [])

    def test_merge_backup_falls_back_to_the_selected_source(self):
        app = self.make_app()
        failed = concurrent.futures.Future(); failed.set_exception(OSError('no backup'))
        self.assertEqual(app.merge_backup('https://a/live.m3u8', {'Referer': 'x'}, [(failed, SimpleNamespace(source='B'))]),
                         ('https://a/live.m3u8', {'Referer': 'x'}))
        ready = concurrent.futures.Future(); ready.set_result(('https://b/live.m3u8', {}))
        local = SimpleNamespace(add_merged=lambda sources: ('http://127.0.0.1:1/m/x.m3u8', len(sources)))
        app.get_relay = lambda: local
        self.assertEqual(app.merge_backup('https://a/live.m3u8', {}, [(ready, SimpleNamespace(source='B'))]),
                         ('http://127.0.0.1:1/m/x.m3u8', {}))
        self.assertEqual(app.stream_notes['http://127.0.0.1:1/m/x.m3u8'], ' Backup: B.')

    def test_merge_backup_keeps_the_merged_session_while_backups_join(self):
        app = self.make_app()
        ready = concurrent.futures.Future(); ready.set_result(('https://b/live.m3u8', {}))
        local = SimpleNamespace(add_merged=lambda sources: ('http://127.0.0.1:1/m/x.m3u8', 1), kept=lambda url: [0])
        app.get_relay = lambda: local
        self.assertEqual(app.merge_backup('https://a/live.m3u8', {}, [(ready, SimpleNamespace(source='B'))]),
                         ('http://127.0.0.1:1/m/x.m3u8', {}))
        self.assertNotIn('http://127.0.0.1:1/m/x.m3u8', app.stream_notes)

    def test_merge_backup_skips_a_backup_that_resolves_to_the_same_stream(self):
        app = self.make_app()
        first, duplicate, other = concurrent.futures.Future(), concurrent.futures.Future(), concurrent.futures.Future()
        first.set_result(('https://b/live.m3u8', {})); duplicate.set_result(('https://b/live.m3u8', {}))
        other.set_result(('https://c/live.m3u8', {}))
        offered = []
        def add_merged(sources):
            offered.append(sources); return 'http://127.0.0.1:1/m/x.m3u8', len(sources)
        local = SimpleNamespace(add_merged=add_merged, kept=lambda url: [0, 1, 2])
        app.get_relay = lambda: local
        app.merge_backup('https://a/live.m3u8', {}, [(first, SimpleNamespace(source='B')),
                                                     (duplicate, SimpleNamespace(source='C')),
                                                     (other, SimpleNamespace(source='D'))])
        self.assertEqual([url for url, _ in offered[0]], ['https://a/live.m3u8', 'https://b/live.m3u8', 'https://c/live.m3u8'])




class BackupChoiceTest(unittest.TestCase):
    """With several working backups the relay keeps the one that resumes exactly where the primary stopped."""
    def prepared(self, sources, names, clocks, *, segment_delay=0, playlist_delay=None):
        server, probed = relay.Relay(), []
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                host = url.split('/')[2]
                relay.time.sleep((playlist_delay or {}).get(host, 0))
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\n{names[host]}{n:03d}.ts' for n in range(6)]) + '\n').encode()
            probed.append(url)
            relay.time.sleep(segment_delay)
            return ts_with_pts(clocks[url.split('/')[2]] * 90000)
        try:
            with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
                url, usable = server.add_merged([(f'https://{host}/live.m3u8', {}) for host in sources])
            session = next(iter(server.merged.values()))
            return url, usable, session, server.kept(url), probed
        finally:
            server.close()

    def test_prefers_the_backup_sharing_the_primary_clock(self):
        names = {'main': 'a', 'other': 'b', 'same': 'c'}
        clocks = {'main': 1000, 'other': 90_000, 'same': 1010}
        _, usable, session, kept, _ = self.prepared(['main', 'other', 'same'], names, clocks)
        self.assertEqual((usable, kept), (2, [0, 2]))
        self.assertIn('same', session.sources[session.kept[1]]['url'])

    def test_prefers_the_backup_sharing_segment_names(self):
        names = {'main': 'seg', 'other': 'x', 'mirror': 'seg'}
        clocks = {'main': 1000, 'other': 50_000, 'mirror': 90_000}
        _, _, session, kept, _ = self.prepared(['main', 'other', 'mirror'], names, clocks)
        self.assertEqual(kept, [0, 2])

    def test_a_backup_sharing_names_needs_no_segment_download(self):
        names = {'main': 'seg', 'mirror': 'seg', 'other': 'x'}
        _, _, _, kept, probed = self.prepared(['main', 'mirror', 'other'], names, {'main': 1000, 'mirror': 90_000, 'other': 1000})
        self.assertEqual((kept, probed), ([0, 1], []))

    def test_the_primary_segment_is_downloaded_once_however_many_backups_are_compared(self):
        names = {'main': 'a', 'other': 'b', 'same': 'c'}
        clocks = {'main': 1000, 'other': 90_000, 'same': 1010}
        _, _, _, kept, probed = self.prepared(['main', 'other', 'same'], names, clocks)
        self.assertEqual(kept, [0, 2])
        self.assertEqual(sorted(url.split('/')[2] for url in probed), ['main', 'other', 'same'])

    def test_backups_are_compared_together_not_one_after_another(self):
        names = {'main': 'a', 'other': 'b', 'same': 'c'}
        clocks = {'main': 1000, 'other': 90_000, 'same': 1010}
        started = relay.time.monotonic()
        _, _, _, kept, _ = self.prepared(['main', 'other', 'same'], names, clocks, segment_delay=.3)
        self.assertEqual(kept, [0, 2])
        self.assertLess(relay.time.monotonic() - started, .75, 'three 0.3 s downloads in a row take 0.9 s')

    def test_a_backup_whose_playlist_is_slow_does_not_hold_up_playback(self):
        names = {'main': 'seg', 'slow': 'x', 'mirror': 'seg'}
        clocks = {'main': 1000, 'slow': 1000, 'mirror': 1000}
        started = relay.time.monotonic()
        with patch.object(relay.Merged, 'PREPARE_WAIT', .3, create=True):
            _, usable, session, kept, _ = self.prepared(['main', 'slow', 'mirror'], names, clocks, playlist_delay={'slow': 2})
        self.assertLess(relay.time.monotonic() - started, 1.5)
        self.assertEqual((usable, kept), (2, [0, 2]))

    def test_keeps_the_first_backup_when_none_line_up(self):
        names = {'main': 'a', 'one': 'b', 'two': 'c'}
        clocks = {'main': 1000, 'one': 50_000, 'two': 90_000}
        _, _, _, kept, _ = self.prepared(['main', 'one', 'two'], names, clocks)
        self.assertEqual(kept, [0, 1])

    def test_a_single_backup_is_used_as_is_without_probing(self):
        names = {'main': 'a', 'one': 'b'}
        _, usable, _, kept, probed = self.prepared(['main', 'one'], names, {'main': 1000, 'one': 90_000})
        self.assertEqual((usable, kept, probed), (2, [0, 1], []))

    def test_merge_backup_waits_a_moment_for_every_candidate_and_names_the_one_kept(self):
        app = BackupSelectionTest.make_app(self)
        first, second = concurrent.futures.Future(), concurrent.futures.Future()
        first.set_result(('https://b/live.m3u8', {})); second.set_result(('https://c/live.m3u8', {}))
        offered = []
        def add_merged(sources): offered.append(sources); return 'http://127.0.0.1:1/m/x.m3u8', 2
        local = SimpleNamespace(add_merged=add_merged, kept=lambda url: [0, 2])
        app.get_relay = lambda: local
        result = app.merge_backup('https://a/live.m3u8', {}, [(first, SimpleNamespace(source='B')), (second, SimpleNamespace(source='C'))])
        self.assertEqual(result, ('http://127.0.0.1:1/m/x.m3u8', {}))
        self.assertEqual([url for url, _ in offered[0]], ['https://a/live.m3u8', 'https://b/live.m3u8', 'https://c/live.m3u8'])
        self.assertEqual(app.stream_notes['http://127.0.0.1:1/m/x.m3u8'], ' Backup: C.')

    def test_merge_backup_stops_waiting_for_a_slow_candidate_after_the_grace(self):
        app = BackupSelectionTest.make_app(self)
        ready, slow = concurrent.futures.Future(), concurrent.futures.Future()
        ready.set_result(('https://b/live.m3u8', {}))
        offered = []
        local = SimpleNamespace(add_merged=lambda sources: (offered.append(sources), ('http://127.0.0.1:1/m/x.m3u8', 2))[1])
        app.get_relay = lambda: local
        started = relay.time.monotonic()
        app.merge_backup('https://a/live.m3u8', {}, [(ready, SimpleNamespace(source='B')), (slow, SimpleNamespace(source='C'))], grace=.3)
        self.assertLess(relay.time.monotonic() - started, 2)
        self.assertEqual(len(offered[0]), 2)


class AsyncBackupTest(unittest.TestCase):
    """The primary starts on time; backups that miss the short window join while it plays."""

    @staticmethod
    def reload(session):
        for index in range(len(session.sources)):
            try: session.load(index)
            except relay.urllib.error.URLError: session.sources[index]['failures'] += 1

    def test_primary_starts_before_a_slow_backup_and_the_backup_joins_later(self):
        server = relay.Relay(); self.addCleanup(server.close)
        release = relay.threading.Event(); self.addCleanup(release.set)
        def fetch(url, *args, **kwargs):
            if 'backup' in url and url.endswith('.m3u8'):
                release.wait(5)
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\nseg-{n:03d}.ts' for n in range(6)]) + '\n').encode()
            return ts_with_pts(int(url[-6:-3]) * 180000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'PREPARE_WAIT', .2), \
                patch.object(relay.Merged, 'start'):
            started = relay.time.monotonic()
            url, usable = server.add_merged([('https://primary.example/live.m3u8', {}),
                                             ('https://backup.example/live.m3u8', {})], minimum=1)
            elapsed = relay.time.monotonic() - started
            session = next(iter(server.merged.values()))
            self.assertLess(elapsed, 1)
            self.assertEqual((usable, session.kept), (1, [0]))
            release.set()
            self.assertEqual(session.wait_backups(3), 2)
            self.assertEqual(session.kept, [0, 1])
        self.assertTrue(url.endswith('.m3u8'))

    def test_a_backup_that_misses_the_start_window_joins_and_fails_over(self):
        server = relay.Relay(); self.addCleanup(server.close)
        state = {'down': False, 'newest': 10, 'delay': True}
        def fetch(url, *args, **kwargs):
            if 'backup' in url and url.endswith('.m3u8') and state['delay']:
                relay.time.sleep(.35); state['delay'] = False
            if 'primary' in url and state['down']: raise relay.urllib.error.URLError('down')
            if url.endswith('.m3u8'):
                lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:2', f'#EXT-X-MEDIA-SEQUENCE:{state["newest"] - 7}']
                for n in range(state['newest'] - 7, state['newest'] + 1):
                    lines.extend(['#EXTINF:2,', f'seg-{n:03d}.ts'])
                return ('\n'.join(lines) + '\n').encode()
            return ts_with_pts(int(url[-6:-3]) * 180000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'PREPARE_WAIT', .15), \
                patch.object(relay.Merged, 'start'):
            url, usable = server.add_merged([('https://primary.example/live.m3u8', {}),
                                             ('https://backup.example/live.m3u8', {})], minimum=1)
            session = next(iter(server.merged.values()))
            self.assertEqual((usable, session.kept), (1, [0]))
            self.assertEqual(session.wait_backups(3), 2)
            self.assertEqual(session.kept, [0, 1])
            with patch.object(relay, '_download', side_effect=fetch):
                session.pump()
                state.update(down=True, newest=12)
                self.reload(session); self.reload(session)
                session.pump(session.steer())
        self.assertEqual((session.active, session.timeline.last.name), (1, 'seg-012.ts'))
        self.assertTrue(url.endswith('.m3u8'))

    def test_a_late_backup_with_longer_segments_raises_the_target_duration(self):
        server = relay.Relay(); self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                if 'backup' in url:
                    relay.time.sleep(.35)
                    return b'#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:6,\nb0.ts\n#EXTINF:6,\nb1.ts\n'
                return b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:2,\na0.ts\n#EXTINF:2,\na1.ts\n'
            return ts_with_pts(180000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'PREPARE_WAIT', .15), \
                patch.object(relay.Merged, 'start'):
            _, usable = server.add_merged([('https://primary.example/live.m3u8', {}),
                                           ('https://backup.example/live.m3u8', {})], minimum=1)
            session = next(iter(server.merged.values()))
            self.assertEqual((usable, session.kept, session.timeline.target), (1, [0], 2))
            self.assertEqual(session.wait_backups(3), 2)
            self.assertEqual(session.kept, [0, 1])
            self.assertEqual(session.timeline.target, 6)

    def test_prepare_bounds_the_primary_playlist_load(self):
        server = relay.Relay(); self.addCleanup(server.close)
        seen = []
        original = relay.Merged._try_load
        def spy(session, index, timeout=None, attempts=None):
            seen.append((index, timeout, attempts))
            return original(session, index, timeout, attempts)
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                return b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:2,\nseg-001.ts\n'
            return ts_with_pts(180000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, '_try_load', spy), \
                patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}),
                               ('https://backup.example/live.m3u8', {})], minimum=1)
        self.assertEqual(seen[0], (0, relay.Merged.PRIMARY_TIMEOUT, 1))
        self.assertEqual(seen[1], (1, None, 1))

    def test_merge_backup_promotes_a_resolved_backup_when_the_selected_playlist_fails(self):
        app = BackupSelectionTest.make_app(self)
        server = relay.Relay(); self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if 'primary' in url: raise relay.urllib.error.URLError('down')
            if url.endswith('.m3u8'):
                return b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:2,\nseg-001.ts\n'
            return ts_with_pts(180000)
        futures = []
        for host, name in (('backup', 'B'), ('other', 'C')):
            future = concurrent.futures.Future(); future.set_result((f'https://{host}.example/live.m3u8', {}))
            futures.append((future, SimpleNamespace(source=name)))
        app.get_relay = lambda: server
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            merged, headers = app.merge_backup('https://primary.example/live.m3u8', {}, futures)
            session = next(iter(server.merged.values()))
        self.assertTrue(merged and merged.endswith('.m3u8'))
        self.assertEqual(app.stream_notes[merged], ' Fallback: B. Backups: C.')
        self.assertEqual([source['url'] for source in session.sources],
                         ['https://backup.example/live.m3u8', 'https://other.example/live.m3u8'])
        self.assertEqual(session.kept, [0, 1])


class RelayServerTests(unittest.TestCase):
    def test_player_dropping_a_kept_alive_connection_prints_nothing(self):
        import contextlib, io, socket, struct, time
        from sportscli import relay
        server = relay.Relay(); errors = io.StringIO()
        try:
            with contextlib.redirect_stderr(errors):
                connection = socket.create_connection(('127.0.0.1', server.http.server_port))
                connection.sendall(b'GET /missing HTTP/1.1\r\nHost: test\r\n\r\n'); connection.recv(1000)
                # An abortive close resets the connection while the handler waits for the next request.
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0)); connection.close()
                time.sleep(.3)
        finally:
            server.close()
        self.assertEqual(errors.getvalue(), '')


    def test_a_request_that_times_out_on_a_kept_alive_connection_is_not_sent_again(self):
        import http.server, threading, time
        served = []
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args): pass
            def do_GET(self):
                served.append(self.path)
                if len(served) > 1: time.sleep(2)
                self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'ok')
        origin = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler); origin.daemon_threads = True
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        pool = relay._Pool()
        url = f'http://127.0.0.1:{origin.server_port}/seg.ts'
        try:
            pool.request(url, {}, 1, 100)
            started = time.monotonic()
            with self.assertRaises(TimeoutError): pool.request(url, {}, .5, 100)
            self.assertLess(time.monotonic() - started, .9)
            self.assertEqual(len(served), 2)
        finally:
            pool.close(); origin.shutdown(); origin.server_close()


class EncryptedMediaTest(unittest.TestCase):
    BASE = 'https://example.com/live/index.m3u8'

    def test_parse_media_keeps_an_aes_key_and_an_init_section(self):
        text = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n'
                '#EXT-X-KEY:METHOD=AES-128,URI="keys/k1.bin",IV=0x0102,KEYFORMAT="identity"\n'
                '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2,\na.ts\n')
        parsed = merge.parse_media(text, self.BASE)
        self.assertEqual(parsed.key, {'METHOD': 'AES-128', 'URI': 'keys/k1.bin', 'IV': '0x0102', 'KEYFORMAT': 'identity'})
        self.assertEqual(parsed.init, 'https://example.com/live/init.mp4')
        plain = merge.parse_media('#EXTM3U\n#EXTINF:2,\na.ts\n', self.BASE)
        self.assertEqual((plain.key, plain.init), (None, None))

    def test_method_none_is_ignored_and_other_methods_still_fall_back(self):
        nokey = '#EXTM3U\n#EXT-X-KEY:METHOD=NONE,URI="k"\n#EXTINF:2,\na.ts\n'
        self.assertIsNone(merge.parse_media(nokey, self.BASE).key)
        with self.assertRaises(merge.Unsupported):
            merge.parse_media('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"\n#EXTINF:2,\na.ts\n', self.BASE)

    def test_render_emits_the_key_then_the_map_before_the_first_segment(self):
        timeline = merge.Timeline()
        timeline.commit(0, merge.Segment(0, 'https://e/0.ts', 2.0), False, 'k0',
                        key_url='http://127.0.0.1:1/resource/r', key_iv='0xAB')
        lines = timeline.render(lambda key: f'{key}.ts',
                                init_url='http://127.0.0.1:1/init/i').splitlines()
        self.assertEqual(lines[5:9], ['#EXT-X-KEY:METHOD=AES-128,URI="http://127.0.0.1:1/resource/r",IV=0xAB',
                                      '#EXT-X-MAP:URI="http://127.0.0.1:1/init/i"', '#EXTINF:2.000,', 'k0.ts'])
        plain = merge.Timeline()
        plain.commit(0, merge.Segment(0, 'https://e/0.ts', 2.0), False, 'k0')
        self.assertNotIn('#EXT-X-KEY', plain.render(lambda key: key))

    def test_a_source_switch_that_changes_the_key_tags_each_segment(self):
        timeline = merge.Timeline()
        timeline.commit(0, merge.Segment(0, 'https://e/0.ts', 2.0), False, 'k0',
                        key_url='http://relay/resource/a', key_iv='0x01')
        timeline.commit(1, merge.Segment(0, 'https://e/1.ts', 2.0), True, 'k1',
                        key_url='http://relay/resource/b')
        timeline.commit(1, merge.Segment(1, 'https://e/2.ts', 2.0), False, 'k2')
        lines = [line for line in timeline.render(lambda key: key).splitlines() if line.startswith('#EXT-X-KEY')]
        self.assertEqual(lines, ['#EXT-X-KEY:METHOD=AES-128,URI="http://relay/resource/a",IV=0x01',
                                 '#EXT-X-KEY:METHOD=AES-128,URI="http://relay/resource/b"',
                                 '#EXT-X-KEY:METHOD=NONE'])


class RelayEncryptionTest(unittest.TestCase):
    def session(self, text):
        return {'url': 'https://origin.example/live/index.m3u8', 'referer': 'https://page.example/', 'renew': None,
                'playlist_lock': relay.threading.Lock(), 'cached_playlist': None, 'cached_until': 0,
                'kind': 'streamfree', 'initial_playlist': text}

    @staticmethod
    def uri(tag):
        return urllib.parse.urlsplit(tag.split('URI="', 1)[1].split('"', 1)[0]).path

    def test_get_playlist_points_keys_and_maps_at_local_resources(self):
        text = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n'
                '#EXT-X-KEY:METHOD=AES-128,URI="keys/k1.bin",IV=0xAB\n'
                '#EXT-X-MAP:URI="/init.mp4"\n#EXTINF:2,\nseg0.ts\n')
        server = relay.Relay()
        try:
            body, kind = server.get_playlist('sid', self.session(text))
            body = body.decode()
            key_line = next(line for line in body.splitlines() if line.startswith('#EXT-X-KEY:'))
            map_line = next(line for line in body.splitlines() if line.startswith('#EXT-X-MAP:'))
            self.assertEqual(key_line, f'#EXT-X-KEY:METHOD=AES-128,URI="{server.base}/resource/'
                                       + self.uri(key_line).rsplit('/', 1)[1] + '",IV=0xAB')
            self.assertEqual(map_line, f'#EXT-X-MAP:URI="{server.base}/init/' + self.uri(map_line).rsplit('/', 1)[1] + '"')
            self.assertEqual(kind, 'application/vnd.apple.mpegurl')
            # Encrypted segments are ciphertext, so the unwrapper must not see them.
            self.assertIn(server.base + '/raw/', body)
            with patch.object(relay, '_download', return_value=b'0123456789abcdef'):
                self.assertEqual(server.get(self.uri(key_line)), (b'0123456789abcdef', 'application/octet-stream'))
                segment = next(line for line in body.splitlines() if line.startswith(server.base + '/raw/'))
                self.assertEqual(server.get(urllib.parse.urlsplit(segment).path), (b'0123456789abcdef', 'video/mp2t'))
        finally:
            server.close()

    def test_plain_segments_keep_the_image_unwrapper(self):
        text = '#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nseg0.ts\n'
        server = relay.Relay()
        try:
            body = server.get_playlist('sid', self.session(text))[0].decode()
            self.assertIn('/segment/', body)
            self.assertNotIn('/raw/', body)
        finally:
            server.close()

    def test_init_resource_is_served_as_mp4(self):
        server = relay.Relay()
        try:
            key = server.keep('sid', 'https://origin.example/init.mp4', 'https://page.example/')
            with patch.object(relay, '_download', return_value=b'\x00\x00\x00\x18ftyp'):
                self.assertEqual(server.get('/init/' + key), (b'\x00\x00\x00\x18ftyp', 'video/mp4'))
                self.assertEqual(server.get('/resource/' + key), (b'\x00\x00\x00\x18ftyp', 'application/octet-stream'))
        finally:
            server.close()


class MergedEncryptionTest(unittest.TestCase):
    @staticmethod
    def media_playlist(key, iv, prefix):
        return ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n'
                f'#EXT-X-KEY:METHOD=AES-128,URI="{key}",IV={iv}\n#EXT-X-MAP:URI="init.mp4"\n' +
                ''.join(f'#EXTINF:2,\n{prefix}-seg-{n:03d}.ts\n' for n in range(6))).encode()

    def fetch(self, url, *args, **kwargs):
        if url.endswith('key.bin'): return b'k' * 16
        if url.endswith('init.mp4'): return b'init'
        if url.endswith('.m3u8'):
            primary = 'primary' in url
            return self.media_playlist('key.bin', '0xAB' if primary else '0xCD', 'p' if primary else 'b')
        # The backup's clock runs a minute ahead, so a switch needs no replay alignment.
        offset = 0 if 'p-seg' in url else 60
        return ts_with_pts((int(re.search(r'seg-(\d+)', url).group(1)) + offset) * 180000)

    def test_merged_renders_the_active_sources_key_and_init(self):
        server = relay.Relay()
        try:
            with patch.object(relay, '_download', side_effect=self.fetch), patch.object(relay.Merged, 'start'):
                url, usable = server.add_merged([('https://primary.example/live.m3u8', {'Referer': 'https://page.example/'}),
                                                 ('https://backup.example/live.m3u8', {'Referer': 'https://page.example/'})])
                session = next(iter(server.merged.values()))
                self.assertEqual(usable, 2)
                session.pump()
                manifest = session.playlist().decode()
                primary = session.sources[0]
                self.assertEqual(primary['key_iv'], '0xAB')
                self.assertTrue(primary['key_url'].startswith(server.base + '/resource/'))
                self.assertTrue(primary['init_url'].startswith(server.base + '/init/'))
                self.assertIn(f'#EXT-X-KEY:METHOD=AES-128,URI="{primary["key_url"]}",IV=0xAB', manifest)
                self.assertIn(f'#EXT-X-MAP:URI="{primary["init_url"]}"', manifest)
                session.active = 1
                for _ in range(2): session.pump()
                switched = session.playlist().decode()
                self.assertIn(f'#EXT-X-KEY:METHOD=AES-128,URI="{primary["key_url"]}",IV=0xAB', switched)
                self.assertIn(f'#EXT-X-KEY:METHOD=AES-128,URI="{session.sources[1]["key_url"]}",IV=0xCD', switched)
                with patch.object(relay, '_download', side_effect=self.fetch):
                    self.assertEqual(server.get(urllib.parse.urlsplit(primary['key_url']).path)[0], b'k' * 16)
        finally:
            server.close()

    def test_an_unreadable_key_falls_back_to_plain_output(self):
        server = relay.Relay()
        def fetch(url, *args, **kwargs):
            if url.endswith('key.bin'): raise relay.urllib.error.URLError('key unavailable')
            if url.endswith('init.mp4'): return b'init'
            if url.endswith('.m3u8'): return self.media_playlist('key.bin', '0xAB', 'p')
            return ts_with_pts(int(re.search(r'seg-(\d+)', url).group(1)) * 180000)
        try:
            with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
                url, usable = server.add_merged([('https://primary.example/live.m3u8', {})], minimum=1)
                session = next(iter(server.merged.values()))
                self.assertEqual(usable, 1)
                session.pump()
                manifest = session.playlist().decode()
                self.assertIsNone(session.sources[0]['key_url'])
                self.assertNotIn('#EXT-X-KEY', manifest)
                self.assertIn('#EXT-X-MAP', manifest)
        finally:
            server.close()


class MultiSourceAndRebaseTest(unittest.TestCase):
    def test_rebase_ts_shifts_pts_dts_and_pcr_and_wraps_33bit(self):
        pts0 = merge.PTS_MOD - 90000
        dts0 = merge.PTS_MOD - 93000
        pcr0 = merge.PTS_MOD - 96000
        pkt1 = ts_with_pts_dts_pcr(pts0, dts0, pcr0)
        pkt2 = ts_with_pts_dts_pcr((pts0 + 180000) % merge.PTS_MOD, (dts0 + 180000) % merge.PTS_MOD, (pcr0 + 180000) % merge.PTS_MOD)
        seg = pkt1 + pkt2
        self.assertEqual(merge.ts_timestamp_bounds(seg), (dts0, (pts0 + 180000) % merge.PTS_MOD))
        delta = 450000
        rebased = merge.rebase_ts(seg, delta)
        self.assertEqual(merge.first_pts(rebased), (pts0 + delta) % merge.PTS_MOD)
        self.assertEqual(merge._decode_pes_ts(rebased, 26), (dts0 + delta) % merge.PTS_MOD)
        b0, b1, b2, b3, b4 = rebased[6:11]
        got_pcr = (b0 << 25) | (b1 << 17) | (b2 << 9) | (b3 << 1) | (b4 >> 7)
        self.assertEqual(got_pcr, (pcr0 + delta) % merge.PTS_MOD)
        self.assertEqual(b4 & 0x7e, 0x7e)

    def test_merged_rebases_timestamps_across_different_encoder_switch(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        state = {'down': False, 'newest': 6}
        def fetch(url, *args, **kwargs):
            if 'primary' in url and state['down']: raise relay.urllib.error.URLError('down')
            name = 'a' if 'primary' in url else 'b'
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\n{name}{n:03d}.ts' for n in range(state['newest'])]) + '\n').encode()
            n = int(url[-6:-3])
            # Primary starts around 100s, backup around 50,000s (unrelated clock).
            base = 100 * 90000 if name == 'a' else 50000 * 90000
            p0 = base + n * 180000
            return ts_with_pts_dts_pcr(p0, p0, p0) + ts_with_pts_dts_pcr(p0 + 90000, p0 + 90000, p0 + 90000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}),
                               ('https://backup.example/live.m3u8', {})])
            session = next(iter(server.merged.values()))
            session.pump()
            state.update(down=True, newest=8)
            for idx in (0, 1):
                try: session.load(idx)
                except relay.urllib.error.URLError: session.sources[idx]['failures'] += 1
            session.sources[0]['failures'] = 2
            self.assertTrue(session.switch('down'))
            session.pump()
        # Upstream raw clock for backup is tracked on timeline.end_pts, while served bytes are rebased continuously.
        self.assertGreater(session.timeline.end_pts, 40000 * 90000)
        pts_chain = [merge.first_pts(session.segment(str(k))) for k in range(len(session.timeline.entries))]
        for earlier, later in zip(pts_chain, pts_chain[1:]):
            diff = merge.pts_seconds(later, earlier)
            self.assertGreater(diff, 0.5)
            self.assertLess(diff, 3.0)

    def test_stray_bytes_inside_a_segment_do_not_hide_the_video_after_them(self):
        packets = [ts_pes(0x100, 0xE0, k * 45000) for k in range(30)]
        whole = b''.join(packets)
        joined = b''.join(packets[:10]) + b'\x00\x47' * 28 + b'\x00' + b''.join(packets[10:])
        self.assertEqual(relay._media(whole), whole)
        self.assertEqual(relay._media(whole + b'\x47\x00'), whole, 'an unfinished last packet is dropped')
        self.assertEqual(relay._media(joined), whole)
        first, last, frames = merge.video_bounds(relay._media(joined))
        self.assertEqual((merge.pts_seconds(last, first), frames), (14.5, 30))

    def test_audio_muxed_away_from_video_does_not_push_each_segment_later(self):
        # A real restream: each segment is listed as 9.28 s but holds 2 s of video, and its audio is stamped
        # 7.3 s before its video. Measured across both, each segment seemed to overlap the last by 7.3 s, so
        # the relay pushed every one later: 2 s of picture, then 7 s frozen, with the sound still going.
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:10', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:9.28,\nseg{n:03d}.ts' for n in range(6)]) + '\n').encode()
            start = (2000 + 2 * int(url[-6:-3])) * 90000
            video = b''.join(ts_pes(0x100, 0xE0, start + k * 45000) for k in range(4))
            audio = b''.join(ts_pes(0x101, 0xC0, start - 657000 + k * 45000) for k in range(4))
            return audio + video
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'), \
                patch.object(relay.telemetry, 'event') as recorded:
            server.add_merged([('https://only.example/live.m3u8', {}), ('https://backup.example/live.m3u8', {})])
            session = next(iter(server.merged.values()))
            for _ in range(4): session.pump()
            entries = list(session.timeline.entries)
            self.assertGreaterEqual(len(entries), 3)
            starts = [merge.video_bounds(session.segment(entry[1]))[0] for entry in entries]
        for earlier, later in zip(starts, starts[1:]):
            self.assertAlmostEqual(merge.pts_seconds(later, earlier), 2.0, places=2)
        self.assertTrue(all(abs(entry[2] - 2.0) < .01 for entry in entries), [entry[2] for entry in entries])
        # Recorded once, so sports --report shows which source was broken.
        self.assertEqual([c.args[0] for c in recorded.call_args_list].count('relay_short_segments'), 1)
        self.assertNotIn('relay_rebase', [c.args[0] for c in recorded.call_args_list])

    def test_merged_aggregates_multiple_backups_and_fails_over_through_pool(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        down = set()
        def fetch(url, *args, **kwargs):
            host = url.split('/')[2]
            if host in down: raise relay.urllib.error.URLError('down')
            if url.endswith('.m3u8'):
                return ('\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:2', '#EXT-X-MEDIA-SEQUENCE:0'] +
                                  [f'#EXTINF:2,\n{host}-seg-{n:03d}.ts' for n in range(10)]) + '\n').encode()
            n = int(url[-6:-3])
            offset = {'s0': 0, 's1': 1000, 's2': 2000, 's3': 3000}[host]
            return ts_with_pts((offset + n * 2) * 90000)
        sources = [(f'https://s{i}/live.m3u8', {}) for i in range(4)]
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            url, usable = server.add_merged(sources, max_sources=4)
            session = next(iter(server.merged.values()))
            self.assertEqual((usable, server.kept(url)), (4, [0, 1, 2, 3]))
            session.pump()
            down.add('s0')
            session.sources[0]['failures'] = 2
            self.assertTrue(session.switch('s0 failed'))
            self.assertEqual(session.active, 1)
            session.pump()
            down.add('s1')
            session.sources[1]['failures'] = 2
            self.assertTrue(session.switch('s1 failed'))
            self.assertEqual(session.active, 2)
            session.pump()
        self.assertEqual(session.timeline.last_source, 2)

    def test_merged_mirror_commit_uses_mirror_index_and_keys(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if url.endswith('key.bin'): return b'k' * 16
            if url.endswith('.m3u8'):
                seq = 0 if 'primary' in url else 50
                key = 'p-key.bin' if 'primary' in url else 'm-key.bin'
                return ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n'
                        f'#EXT-X-MEDIA-SEQUENCE:{seq}\n'
                        f'#EXT-X-KEY:METHOD=AES-128,URI="{key}"\n' +
                        ''.join(f'#EXTINF:2,\nseg-{n:03d}.ts\n' for n in range(8))).encode()
            if 'primary' in url: raise TimeoutError('timed out')
            return ts_with_pts(int(url[-6:-3]) * 180000)
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}),
                               ('https://mirror.example/live.m3u8', {})])
            session = next(iter(server.merged.values()))
            session.pump()
        self.assertEqual(session.active, 1)
        self.assertEqual(session.timeline.last_source, 1)
        self.assertEqual(session.timeline.entries[-1][4], session.sources[1]['key_url'])

    def test_media_rejects_truncated_transport_stream(self):
        with self.assertRaises(ValueError):
            relay._media(b'\x47' + b'\x00' * 100)
        with self.assertRaises(ValueError):
            relay._media(b'\x47' + b'\x00' * 187 + b'\x00' + b'\x00' * 187)
        valid_two = ts_with_pts(90000) + ts_with_pts(180000)
        self.assertEqual(relay._media(valid_two + b'\x00'), valid_two)

    def test_trim_to_keyframe_drops_leading_non_idr_packets_and_keeps_pat_pmt(self):
        def pes_pkt(pid, stream_id, pts, payload):
            pes = bytes([0x00, 0x00, 0x01, stream_id, 0x00, 0x00, 0x80, 0x80, 0x05]) + merge._encode_pes_ts(pts, 2) + payload
            pkt = bytes([0x47, 0x40 | ((pid >> 8) & 0x1f), pid & 0xff, 0x10]) + pes
            return pkt + b'\xff' * (188 - len(pkt))

        # PAT mapping program 1 -> PMT PID 0x1000
        pat_sec = b'\x00\xb0\x0d\x00\x01\xc1\x00\x00\x00\x01\xf0\x00' + b'\x00\x00\x00\x00'
        pat = b'\x47\x40\x00\x10\x00' + pat_sec + b'\xff' * (188 - 5 - len(pat_sec))
        non_idr = pes_pkt(0x0100, 0xe0, 100 * 90000, b'\x00\x00\x01\x09\xf0\x00\x00\x01\x01')
        old_aud = pes_pkt(0x0101, 0xc0, 100 * 90000, b'\xff\xf1\x50\x80')
        idr_vid = pes_pkt(0x0100, 0xe0, 101 * 90000, b'\x00\x00\x01\x67\x42\x00\x00\x01\x65')
        new_aud = pes_pkt(0x0101, 0xc0, 101 * 90000, b'\xff\xf1\x50\x80')

        mid_gop = pat + non_idr + old_aud + idr_vid + new_aud
        self.assertEqual(merge.trim_to_keyframe(mid_gop), pat + idr_vid + new_aud)
        already_aligned = pat + idr_vid + new_aud
        self.assertEqual(merge.trim_to_keyframe(already_aligned), already_aligned)

    def test_fetch_resolver_retries_transient_502(self):
        import http.server, threading
        attempts = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                attempts.append(self.path)
                if len(attempts) == 1:
                    self.send_response(502); self.send_header('Content-Length', '3'); self.end_headers(); self.wfile.write(b'bad')
                    return
                self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'ok')
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{srv.server_port}'
        try:
            self.assertEqual(relay.fetch_resolver(base + '/api/hls?url=x', base, {}, attempts=2), b'ok')
            self.assertEqual(len(attempts), 2)
        finally:
            srv.shutdown(); srv.server_close()

    def test_load_tolerates_minor_segment_duration_overshoot(self):
        server = relay.Relay()
        self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if 'primary' in url:
                return b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\na0.ts\n'
            return b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.99,\nb0.ts\n'
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            _, usable = server.add_merged([('https://primary.example/live.m3u8', {}),
                                           ('https://backup.example/live.m3u8', {})])
        self.assertEqual(usable, 2)


if __name__ == '__main__':
    unittest.main()
