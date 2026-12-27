import random
import unittest
from unittest.mock import patch

from sportscli import audiosync, merge, relay


def onsets(seconds, seed, hz=audiosync.HZ):
    """A loudness-change curve with irregular bursts, like commentary over crowd noise."""
    rng = random.Random(seed)
    return [rng.random() ** 6 for _ in range(int(seconds * hz))]


def keyframe_packet(pts):
    """One transport-stream packet: a video PES at pts whose payload starts an IDR picture."""
    p = merge._encode_pes_ts(pts, 2)
    pes = b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + p + b'\x00\x00\x01\x65'
    return b'\x47\x41\x00\x10' + pes + b'\xff' * (184 - len(pes))


def segment_with_keyframes(start, every=.5, count=4):
    return b''.join(keyframe_packet(start + round(i * every * 90000)) for i in range(count))


class MatcherTest(unittest.TestCase):
    def test_finds_the_delay_between_two_copies_of_one_sound(self):
        game = onsets(60, seed=1)
        rng = random.Random(2)
        main = game[1000:4000]  # 10 s to 40 s
        later = [value * .7 + rng.random() * .02 for value in game[1321:5000]]  # starts 3.21 s later, quieter, noisy
        lag, score, margin = audiosync.best_lag(main, later)
        self.assertAlmostEqual(lag, -3.21, delta=.02)
        self.assertGreater(score, .7)  # scored at 20 Hz, where the 3.21 s delay falls between steps
        self.assertGreater(margin, .3)

    def test_refuses_sound_that_matches_equally_well_everywhere(self):
        beat = ([1.0] + [0.0] * 49) * 60  # a click every half second
        self.assertIsNone(audiosync.best_lag(beat[:3000], beat[7:3007]))
        self.assertIsNone(audiosync.best_lag([0.0] * 3000, [0.0] * 3000))

    def test_unrelated_sounds_do_not_match(self):
        self.assertIsNone(audiosync.best_lag(onsets(30, seed=3), onsets(30, seed=4)))

    def test_clock_offset_maps_one_sources_timestamps_onto_the_others(self):
        game = onsets(60, seed=5)
        # Main's chunk starts at game second 10 with pts 1000 s; the other's at game second 13 with pts 50 s.
        main = audiosync.Chunk(game[1000:4000], 1000 * 90000)
        other = audiosync.Chunk(game[1300:4500], 50 * 90000)
        delta, _ = audiosync.clock_offset(main, other)
        # Game second 20 is pts 1010 s in main and 57 s in other.
        self.assertAlmostEqual(merge.pts_seconds(delta, 0), 1010 - 57, delta=.02)

    def test_decoder_start_up_does_not_pull_the_match_to_zero_delay(self):
        game = onsets(60, seed=6)
        main, later = game[1000:4000], game[1500:5000]
        main[0] = later[0] = 50.0  # each decode starts with a loud onset of its own
        settled = audiosync._settle(main), audiosync._settle(later)
        self.assertAlmostEqual(audiosync.best_lag(*settled)[0], -5.0, delta=.02)


class CutTest(unittest.TestCase):
    def test_a_segment_is_cut_at_the_first_keyframe_from_the_moment_on(self):
        data = segment_with_keyframes(90000 * 100)
        cut = merge.trim_to_keyframe(data, 90000 * 101)
        self.assertEqual(merge.first_pts(cut), 90000 * 101)
        self.assertEqual(len(cut), 2 * 188)
        self.assertIsNone(merge.trim_to_keyframe(data, 90000 * 103))
        self.assertEqual(merge.trim_to_keyframe(data, 90000 * 99), data)


class AudioAlignedFailoverTest(unittest.TestCase):
    """Two encoders with unrelated clocks; the backup shows each moment 3 s later than the primary."""
    BACKUP_CLOCK = 500 * 90000
    BACKUP_DELAY = 3 * 90000

    def session(self, state):
        server = relay.Relay(); self.addCleanup(server.close)
        def fetch(url, *args, **kwargs):
            if 'primary' in url and state['down']: raise relay.urllib.error.URLError('down')
            name = 'a' if 'primary' in url else 'b'
            if url.endswith('.m3u8'):
                lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:2', f'#EXT-X-MEDIA-SEQUENCE:{state["newest"] - 7}']
                for n in range(state['newest'] - 7, state['newest'] + 1): lines += ['#EXTINF:2,', f'{name}{n:03d}.ts']
                return ('\n'.join(lines) + '\n').encode()
            n = int(url[-6:-3])
            if name == 'a': return segment_with_keyframes(n * 180000)
            return segment_with_keyframes(n * 180000 + self.BACKUP_CLOCK)
        self.fetch = fetch
        with patch.object(relay, '_download', side_effect=fetch), patch.object(relay.Merged, 'start'):
            server.add_merged([('https://primary.example/live.m3u8', {}), ('https://backup.example/live.m3u8', {})])
        return next(iter(server.merged.values()))

    def fail_over(self, session, state):
        committed = []
        original = session.timeline.commit
        session.timeline.commit = lambda i, seg, *a, **k: (committed.append((seg.name, seg.duration)), original(i, seg, *a, **k))
        with patch.object(relay, '_download', side_effect=self.fetch):
            session.pump()
            state.update(down=True, newest=state['newest'] + 2)
            for _ in range(2):
                for index in range(2):
                    try: session.load(index)
                    except relay.urllib.error.URLError: session.sources[index]['failures'] += 1
            session.pump(session.steer())
        return committed

    def test_switch_resumes_at_the_moment_the_audio_says(self):
        state = {'down': False, 'newest': 10}
        session = self.session(state)
        # Primary pts p shows the moment the backup shows at p + clock + delay.
        session.sync[1] = (-(self.BACKUP_CLOCK + self.BACKUP_DELAY)) % merge.PTS_MOD
        committed = self.fail_over(session, state)
        self.assertEqual(session.active, 1)
        primary = [name for name, _ in committed if name.startswith('a')]
        backup = [(name, duration) for name, duration in committed if name.startswith('b')]
        self.assertEqual(primary[-1], 'a010.ts')  # played to 22 s of the primary's clock
        # 22 s on the primary is 25 s on the backup: half-way into b012 (24-26 s), cut at its 25 s keyframe.
        self.assertEqual(backup[0], ('b012.ts', 1.0))

    def test_without_an_audio_match_the_switch_falls_back_to_the_live_edge(self):
        state = {'down': False, 'newest': 10}
        session = self.session(state)
        committed = self.fail_over(session, state)
        self.assertEqual(session.active, 1)
        self.assertTrue(any(name.startswith('b') for name, _ in committed))
        self.assertNotIn(('b012.ts', 1.0), committed)

    def test_a_source_left_for_failing_is_not_gone_back_to_for_speed(self):
        # A flaky primary and a slow backup used to trade places every few seconds.
        session = self.session({'down': False, 'newest': 10})
        self.assertTrue(session.switch('segment failed'))
        self.assertEqual(session.active, 1)
        self.assertFalse(session.switch('falling behind'))
        self.assertEqual(session.active, 1)

    def test_offsets_chain_through_the_chosen_source(self):
        session = relay.Merged.__new__(relay.Merged)
        session.sync, session.pairs = {1: 100, 2: 250}, {}
        self.assertEqual(session.sync_shift(1, 2), (100 - 250) % merge.PTS_MOD)
        self.assertEqual(session.sync_shift(0, 1), (-100) % merge.PTS_MOD)
        self.assertIsNone(session.sync_shift(1, 3))
        self.assertIsNone(session.sync_shift(None, 1))


if __name__ == '__main__':
    unittest.main()
