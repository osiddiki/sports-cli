"""Changes of source must not move the picture back, replay it, or trade places over and over."""
import random
import time
import unittest
from unittest.mock import patch

from sportscli import audiosync, merge, relay, telemetry
from tests.test_audiosync import segment_with_keyframes

CLOCK = 500 * 90000  # how far the second provider's timestamps run ahead of the first one's


class Provider:
    """A live source with 2 s segments: segment n starts at 2n seconds, plus `clock`."""
    def __init__(self, name, clock=0, newest=12):
        self.name, self.clock, self.newest = name, clock, newest
        self.down = self.fail_segments = False

    def answer(self, url):
        if self.down: raise relay.urllib.error.URLError('down')
        if url.endswith('.m3u8'):
            lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:2', f'#EXT-X-MEDIA-SEQUENCE:{self.newest - 9}']
            for n in range(self.newest - 9, self.newest + 1): lines += ['#EXTINF:2,', f'{self.name}{n:04d}.ts']
            return ('\n'.join(lines) + '\n').encode()
        if self.fail_segments: raise OSError('gone')
        return segment_with_keyframes(int(url[-7:-3]) * 180000 + self.clock)


class SwitchCase(unittest.TestCase):
    def session(self, *providers, **options):
        server = relay.Relay(); self.addCleanup(server.close)
        self.providers = {provider.name: provider for provider in providers}
        fetch = lambda url, *a, **k: self.providers[url.split('/')[2].split('.')[0]].answer(url)
        for patcher in (patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'),
                        patch.object(audiosync, 'decoder', return_value=None)):
            patcher.start(); self.addCleanup(patcher.stop)
        self.events = []
        patcher = patch.object(relay.telemetry, 'event', side_effect=lambda kind, **f: self.events.append((kind, f)))
        patcher.start(); self.addCleanup(patcher.stop)
        server.add_merged([(f'https://{p.name}.example/live.m3u8', {}) for p in providers],
                          max_sources=len(providers), **options)
        session = next(iter(server.merged.values()))
        self.shown = []
        original = session.timeline.commit
        def commit(index, segment, *a, **k):
            self.shown.append(segment.name); return original(index, segment, *a, **k)
        session.timeline.commit = commit
        return session

    def reload(self, session, *indices):
        for index in indices or range(len(session.sources)):
            try: session.load(index)
            except relay.urllib.error.URLError: session.sources[index]['failures'] += 1

    def stall(self, session, index, seconds):
        """The source was read just now and has not published for this long."""
        source = session.sources[index]
        source['checked'] = time.monotonic(); source['advanced'] = source['checked'] - seconds

    def of(self, kind):
        return [fields for name, fields in self.events if name == kind]


class ResumeTest(SwitchCase):
    def test_playing_again_after_a_pause_never_shows_video_from_before_it(self):
        # The relay stops reading playlists 45 s after the last request. On the next one it used to judge
        # every source by those old playlists and play a backup's segments from 12 to 17 minutes ago.
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump()
        for source in session.sources: source['advanced'] -= 900; source['checked'] -= 890 if source is session.sources[1] else 900
        session.last_switch -= 900
        a.newest = b.newest = 462
        before = len(self.shown)
        with patch.object(session.stopped, 'wait', side_effect=lambda *_: session.stopped.set()):
            session.requested = time.monotonic()
            pumped = session.pump
            def once(*args):
                try: return pumped(*args)
                finally: session.stopped.set()
            session.pump = once
            session.run()
        after = [int(name[1:5]) for name in self.shown[before:]]
        self.assertTrue(after)
        self.assertGreaterEqual(min(after), 453)

    def test_a_backup_nobody_read_for_minutes_is_not_switched_to(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        backup = session.sources[1]
        backup['advanced'] -= 300; backup['checked'] -= 299
        self.assertFalse(session.healthy(1))

    def test_time_spent_downloading_is_not_a_stall_of_the_source(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        source = session.sources[0]
        source['advanced'] -= 20; source['checked'] -= 19.5  # was current when last read
        self.assertTrue(session.healthy(0))
        source['asked'] = time.monotonic() - 10  # but a reload unanswered for 10 s is one
        self.assertFalse(session.healthy(0))

    def test_a_source_that_publishes_in_bursts_is_not_stalled_between_them(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        session.sources[0]['gaps'] = [4, 3.9, 4]
        self.stall(session, 0, 4)
        self.assertTrue(session.healthy(0))
        self.stall(session, 0, 9)
        self.assertFalse(session.healthy(0))


class LeaveTest(SwitchCase):
    def test_a_short_stall_does_not_jump_to_an_unknown_moment(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        session.pump()
        self.stall(session, 0, 3.8)
        session.steer()
        self.assertEqual(session.active, 0)
        self.stall(session, 0, 6)
        session.steer()
        self.assertEqual(session.active, 1)

    def test_a_short_stall_switches_at_once_when_the_moment_is_known(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        session.pump(); session._learn(0, 1, -CLOCK)
        self.stall(session, 0, 3.8)
        session.steer()
        self.assertEqual(session.active, 1)

    def test_a_source_that_is_down_is_left_at_once_even_without_a_match(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump()
        a.down = True; b.newest += 1
        self.reload(session); self.reload(session)
        session.pump(session.steer())
        self.assertEqual(session.active, 1)
        self.assertTrue(self.shown[-1].startswith('b'))

    def test_one_hanging_segment_is_tried_again_before_jumping_to_an_unknown_moment(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump()
        original, asked = a.answer, []
        def hang(url):
            if url.endswith('0013.ts'):
                asked.append(url)
                if len(asked) == 1: time.sleep(8)
            return original(url)
        a.answer = hang; a.newest += 1; b.newest += 1
        self.reload(session)
        started = time.monotonic(); session.pump(session.steer())
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual((session.active, self.shown[-1], len(asked)), (0, 'a0013.ts', 2))

    def test_a_playlist_that_hangs_is_asked_for_again(self):
        b = Provider('b', CLOCK)
        session = self.session(Provider('a'), b)
        original, asked = b.answer, []
        def hang(url):
            asked.append(url)
            if len(asked) == 1: time.sleep(5)
            return original(url)
        b.answer = hang; b.newest += 1
        started = time.monotonic(); session.load(1)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(session.sources[1]['newest'], 13)

    def test_a_request_that_fails_twice_raises(self):
        def fail(timeout):
            time.sleep(.2); raise TimeoutError
        with self.assertRaises(TimeoutError): relay.ask_again(fail, .05, 1)

    def test_stalling_sources_do_not_trade_places(self):
        providers = [Provider('a'), Provider('b', CLOCK), Provider('c', 2 * CLOCK)]
        session = self.session(*providers)
        session.pump(); session._learn(0, 1, -CLOCK); session._learn(0, 2, -2 * CLOCK)
        for _ in range(8):
            for provider in providers: provider.newest += 1
            self.reload(session)
            self.stall(session, session.active, 3.8)
            session.pump(session.steer())
        self.assertLessEqual(session.switches, 2)

    def test_a_stalled_source_that_publishes_again_is_kept(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump(); session._learn(0, 1, -(CLOCK + 6 * 90000))  # the backup has not shown this moment yet
        self.stall(session, 0, 9)
        session.pump(session.steer())
        self.assertEqual(session.active, 1)
        self.assertEqual({name[0] for name in self.shown}, {'a'})
        a.newest += 1; self.reload(session)
        session.pump(session.steer())
        self.assertEqual(self.shown[-1], 'a0013.ts')
        self.assertEqual((session.active, session.switches), (0, 0))

    def test_segments_downloaded_together_are_not_each_charged_the_whole_wait(self):
        a = Provider('a')
        session = self.session(a, Provider('b', CLOCK))
        original = a.answer
        def slow(url):
            if url.endswith('.ts'): time.sleep(.7)
            return original(url)
        a.answer = slow
        session.pump()  # 6 s of video in about 0.7 s
        self.assertLess(max(session.sources[0]['pace']), .2)


class PlaceTest(SwitchCase):
    def test_known_sound_offset_beats_clocks_that_are_close_by_chance(self):
        # Both restreams started their clocks with the event, 20 s apart: near enough to look like one clock.
        a, b = Provider('a', newest=30), Provider('b', newest=30)
        session = self.session(a, b)
        session.pump(); session._learn(0, 1, 10 * 90000)  # the backup's clock is 10 s behind for the same moment
        a.down = True
        self.reload(session); self.reload(session)
        session.pump(session.steer())
        first = next(name for name in self.shown if name[0] == 'b')
        self.assertEqual(first, 'b0026.ts')  # 62 s on the primary is 52 s on the backup
        [switch] = self.of('relay_switch')
        self.assertEqual((switch['placed'], round(switch['jump'], 1)), ('sound', 0))

    def test_a_backup_far_behind_repeats_as_little_as_it_can_without_freezing(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump(); session._learn(0, 1, -(CLOCK + 40 * 90000))
        a.down = True
        self.reload(session); self.reload(session)
        session.pump(session.steer())
        self.assertEqual([name for name in self.shown if name[0] == 'b'], ['b0012.ts'])
        [switch] = self.of('relay_switch')
        self.assertEqual(round(switch['jump']), -42)

    def test_a_backup_whose_playlist_is_old_is_read_again_before_repeating(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump(); session._learn(0, 1, -(CLOCK + 40 * 90000))
        a.down = True
        self.reload(session, 0); self.reload(session, 0)
        session.sources[1]['checked'] -= 20; session.sources[1]['advanced'] -= 20
        session.pump(session.steer())
        self.assertEqual([name for name in self.shown if name[0] == 'b'], [])

    def test_a_match_is_waited_for_when_a_switch_is_forced(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump()
        def match(index):
            time.sleep(.3); session._learn(0, index, -(CLOCK - 4 * 90000)); return True
        session._match_tail = match
        a.down = True
        self.reload(session); self.reload(session)
        session.pump(session.steer())
        self.assertEqual(next(name for name in self.shown if name[0] == 'b'), 'b0011.ts')

    def test_sound_of_what_was_played_places_a_backup_never_heard_before(self):
        session = self.session(Provider('a', newest=40), Provider('b', CLOCK, newest=40))
        rng = random.Random(3)
        loud = [rng.random() if rng.random() > .7 else 0 for _ in range(200 * audiosync.HZ)]
        def chunk(datas):
            start = merge.first_pts(datas[0]); clock = CLOCK if start >= CLOCK else 0
            second = (start - clock) / 90000 + (5 if clock else 0)  # the backup's clock reads 5 s less for a moment
            at = int(second * audiosync.HZ)
            return audiosync.Chunk(loud[at:at + 2 * len(datas) * audiosync.HZ], start)
        session.pump()
        session.tail = {'source': 0, 'last': 40, 'datas': [(2.0, segment_with_keyframes(n * 180000)) for n in range(31, 41)]}
        with patch.object(audiosync, 'decoder', return_value='ffmpeg'), patch.object(audiosync, 'chunk', side_effect=chunk), \
                patch.object(merge, 'audio_only', side_effect=lambda data: data):  # the test segments carry no sound
            self.assertTrue(session._match_tail(1))
        shift = session.sync_shift(0, 1)
        self.assertAlmostEqual(merge.pts_seconds(shift, CLOCK), -5, delta=.1)

    def test_matching_starts_for_a_backup_that_joined_after_playback(self):
        session = self.session(Provider('a'), Provider('b', CLOCK))
        patch.stopall()
        session.kept = [0]
        release = relay.threading.Event(); self.addCleanup(release.set)
        with patch.object(session, 'run', side_effect=release.wait), patch.object(session, '_sync_loop', side_effect=release.wait), \
                patch.object(audiosync, 'decoder', return_value='ffmpeg'):
            session.start()
            self.assertIsNone(session.sync_thread)
            session.kept = [0, 1]
            session.start()  # every playlist request calls this
            self.assertIsNotNone(session.sync_thread)


class LoopTest(SwitchCase):
    def loop(self, provider):
        """From now on the provider serves its last segments again under new names."""
        original = provider.answer
        start = provider.newest
        def answer(url):
            if url.endswith('.ts') and int(url[-7:-3]) > start: url = f'{url[:-7]}{int(url[-7:-3]) - 3:04d}.ts'
            return original(url)
        provider.answer = answer

    def test_a_source_that_loops_is_left_for_a_backup_that_does_not(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump(); session._learn(0, 1, -CLOCK)
        self.loop(a); a.newest += 1; b.newest += 2
        self.reload(session)
        session.pump(session.steer()); session.pump(session.steer())
        self.assertEqual(session.active, 1)
        self.assertEqual(self.shown, ['a0010.ts', 'a0011.ts', 'a0012.ts', 'b0013.ts', 'b0014.ts'])
        self.assertEqual(self.of('relay_switch')[0]['reason'], 'looping')
        self.assertEqual(len(self.of('relay_repeat')), 1)

    def test_a_loop_with_nowhere_to_go_does_not_freeze_playback_for_good(self):
        a = Provider('a')
        session = self.session(a, Provider('b', CLOCK))
        session.pump(); session.kept = [0]
        for _ in range(6):
            a.answer = lambda url, answer=Provider.answer.__get__(a): answer(url if url.endswith('.m3u8') else url[:-7] + '0012.ts')
            a.newest += 1; self.reload(session, 0); session.pump(session.steer())
        self.assertEqual(self.shown[3:], ['a0016.ts', 'a0017.ts', 'a0018.ts'])


class RecordTest(SwitchCase):
    def test_a_switch_records_why_how_late_how_placed_and_how_far_it_jumped(self):
        a, b = Provider('a'), Provider('b', CLOCK)
        session = self.session(a, b)
        session.pump()
        self.stall(session, 0, 7)
        b.newest += 1; self.reload(session, 1)
        session.pump(session.steer())
        [switch] = self.of('relay_switch')
        self.assertEqual((switch['frm'], switch['to'], switch['reason'], switch['placed'], switch['jump']),
                         (0, 1, 'stalled', 'live edge', None))
        self.assertAlmostEqual(switch['lag'], 7, delta=.5)
        self.assertFalse(switch['flap'])
        self.assertNotIn('http', repr(switch))
        # Matched a little later: now the jump of that switch can be told.
        session._learn(0, 1, -CLOCK)
        [late] = self.of('relay_switch_jump')
        first = next(name for name in self.shown if name[0] == 'b')
        self.assertAlmostEqual(late['jump'], 2 * int(first[1:5]) - 26, delta=.1)

    def test_report_counts_switches_jumps_and_returns(self):
        rows = [{'kind': 'relay_switch', 't': f'2026-12-27T14:00:0{n}', 'run': 'r', 'sid': 's', 'frm': n % 2, 'to': 1 - n % 2,
                 'reason': reason, 'placed': placed, 'jump': jump, 'flap': n > 0}
                for n, (reason, placed, jump) in enumerate([('stalled', 'sound', .2), ('stalled', 'live edge', None),
                                                           ('segment slow', 'clock', 1.5), ('stalled', 'live edge', None)])]
        rows.insert(2, {'kind': 'relay_switch_jump', 't': '2026-12-27T14:00:01.5', 'run': 'r', 'sid': 's', 'frm': 1, 'to': 0, 'jump': -9.0})
        text = telemetry.switch_summary(rows)
        for part in ('4 (stalled 3, segment slow 1)', 'over 1 s: 2', 'over 2 s: 1', 'backwards: 1', 'jump unknown: 1',
                     'back to a source just left: 3'):
            self.assertIn(part, text)


if __name__ == '__main__':
    unittest.main()
