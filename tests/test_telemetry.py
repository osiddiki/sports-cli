import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from sportscli import app, telemetry


class TelemetryTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        patches = [mock.patch.object(app, 'CONFIG', pathlib.Path(root.name) / 'config.json'),
                   mock.patch.dict(os.environ, {'SPORTS_TELEMETRY': '1'}),
                   mock.patch.object(telemetry, '_pruned', False)]
        for patcher in patches:
            patcher.start(); self.addCleanup(patcher.stop)
        self.folder = pathlib.Path(root.name) / 'telemetry'

    def rows(self):
        return [json.loads(line) for path in self.folder.glob('events-*.jsonl') for line in path.read_text().splitlines()]

    def test_events_keep_hosts_but_not_urls_tokens_or_headers(self):
        telemetry.event('play', stream='https://cdn.example.com/live/abc.m3u8?token=s3cret', source='Pitsport',
                        headers={'Referer': 'https://x'}, web_token='hunter2', note='failed at https://a.example/x?sig=1')
        [row] = self.rows()
        text = json.dumps(row)
        self.assertEqual(row['kind'], 'play')
        self.assertTrue(row['stream'].startswith('cdn.example.com#'))
        self.assertIn('a.example#', row['note'])
        for secret in ('s3cret', 'hunter2', 'Referer', 'sig=1', 'headers', 'web_token'):
            self.assertNotIn(secret, text)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(next(self.folder.glob('events-*')).stat().st_mode & 0o777, 0o600)

    def test_turned_off_writes_nothing(self):
        with mock.patch.dict(os.environ, {'SPORTS_TELEMETRY': '0'}):
            telemetry.event('play', source='x')
        self.assertFalse(self.folder.exists())

    def test_mpv_log_becomes_counts_and_a_short_warning_log(self):
        path = telemetry.mpv_log_path()
        path.write_text('\n'.join([
            '[   0.100][v][cplayer] Command line options: http://127.0.0.1:5/m/abc.m3u8',
            '[   1.000][i][vd] Using hardware decoding (videotoolbox).',
            '[   2.000][e][ffmpeg/audio] aac: channel element 1.0 is not allocated',
            '[   2.100][e][ffmpeg/audio] aac: channel element 1.0 is not allocated',
            '[   3.000][w][cplayer] Invalid audio PTS: 2.005333 -> 24.290367',
            '[   4.000][w][ffmpeg] https: Will reconnect at 1000 in 0 second(s), error=Connection reset by peer',
        ]) + '\n')
        summary = telemetry.summarize_mpv_log(path)
        self.assertEqual(summary['counts'], {'hwdec': 1, 'audio_decode': 2, 'audio_pts_reset': 1, 'network': 1})
        self.assertFalse(path.exists())
        kept = path.with_suffix('.warn.log').read_text()
        self.assertIn('Invalid audio PTS', kept)
        self.assertNotIn('Command line options', kept)

    def test_report_lists_what_happened(self):
        telemetry.event('play', source='Pitsport', label='Main feed')
        telemetry.event('relay_short_segments', source=0, listed=9.28, video=2.0)
        telemetry.event('player_exit', status=0, seconds=61.5, mpv={'counts': {'audio_pts_reset': 3}})
        text = telemetry.report(1)
        self.assertIn('relay_short_segments', text)
        self.assertIn('listed=9.28', text)
        self.assertIn('audio_pts_reset', text)

    def test_page_reports_only_client_events(self):
        from sportscli import web
        page = web.Web.__new__(web.Web)
        page.lock = __import__('threading').Lock()
        self.assertEqual(page.client_event({'e': json.dumps({'kind': 'client_stall', 'seconds': 3.2, 'device': 'tv'})}), {'ok': True})
        self.assertEqual(page.client_event({'e': json.dumps({'kind': 'play', 'x': 1})}), {'ok': False})
        self.assertEqual(page.client_event({'e': 'not json'}), {'ok': False})
        [row] = self.rows()
        self.assertEqual((row['kind'], row['seconds'], row['device']), ('client_stall', 3.2, 'tv'))


if __name__ == '__main__':
    unittest.main()
