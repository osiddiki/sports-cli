import os
import pathlib
import tempfile
import unittest
from unittest import mock

from sportscli import app, telemetry, web


class LoggedPlayTest(unittest.TestCase):
    """api/play goes through logged_play: recording a play must never turn a stream that opened into an error."""
    def play(self, result):
        page = web.Web.__new__(web.Web)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(app, 'CONFIG', pathlib.Path(root) / 'config.json'), \
                mock.patch.dict(os.environ, {'SPORTS_TELEMETRY': '1'}), \
                mock.patch.object(page, 'play', create=True, side_effect=result), \
                mock.patch.object(page, 'with_tv_url', create=True, side_effect=lambda data: data):
            try: return page.logged_play({'league': 'nba', 'game': '1', 'i': '0'}), telemetry.read(1)
            except RuntimeError as exc: return exc, telemetry.read(1)

    def test_a_stream_that_opens_is_returned_and_recorded(self):
        data, rows = self.play([{'url': '/tok/p/a.m3u8', 'note': ''}])
        self.assertEqual(data['url'], '/tok/p/a.m3u8')
        self.assertEqual([(r['kind'], r['ok'], r['target']) for r in rows], [('web_play', True, 'game')])

    def test_a_source_that_fails_keeps_its_own_error(self):
        error, rows = self.play(RuntimeError('Source unavailable'))
        self.assertEqual(str(error), 'Source unavailable')
        self.assertEqual([(r['kind'], r['ok']) for r in rows], [('web_play', False)])


if __name__ == '__main__':
    unittest.main()
