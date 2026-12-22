import threading
import unittest
from unittest import mock

from sportscli import app, web


def feed(label, side='unknown'):
    return app.Feed('P', label, url='https://example.com/' + label, kind='hls', side=side)


class WatchNowTest(unittest.TestCase):
    def setUp(self):
        self.page = web.Web.__new__(web.Web)
        self.page.lock, self.page.AUTO_WAIT = threading.Lock(), 0
        self.found = web.Listing([feed('A | 1080p', 'home'), feed('B | HD', 'home'), feed('C | SD', 'home'), feed('D | 720p', 'away')])
        self.found.checks = {i: ('OK', None, 3) for i in range(4)}
        patcher = mock.patch.object(self.page, 'listing', return_value=self.found, create=True)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_the_sharpest_smooth_source_leads_and_a_slow_connection_gets_one_that_fits(self):
        self.assertEqual(self.page.auto_order(self.found, 'home')[0], 0)
        self.assertEqual(self.page.auto_order(self.found, 'home', cap=480), [2, 0, 1])
        self.found.checks[2] = ('OK', 540, 3)
        self.assertEqual(self.page.auto_order(self.found, 'home', cap=480)[0], 2, 'when nothing fits, the lightest')
        self.assertEqual(self.page.auto_order(self.found, 'away'), [3], 'home and away are never mixed')
        self.assertEqual(self.page.backups(self.found, 2, cap=480), [], 'a backup must not bring the heavy picture back')

    def test_through_a_tunnel_it_starts_with_a_picture_a_home_upload_can_carry(self):
        for remote, first in ((True, '3'), (False, '0')):
            self.page.tv_links_on = remote
            with mock.patch.object(self.page, 'play', return_value={'url': '/t/p/x.m3u8'}) as play:
                self.page.play_auto({'i': 'auto'})
            self.assertEqual(play.call_args.args[0]['i'], first)

    def test_one_tap_moves_past_sources_that_do_not_open(self):
        opened = []
        def play(query):
            opened.append(query['i'])
            if query['i'] in ('0', '1'): raise RuntimeError('down')
            return {'url': '/t/p/x.m3u8', 'note': ''}
        with mock.patch.object(self.page, 'play', side_effect=play):
            data = self.page.play_auto({'i': 'auto', 'league': 'nba', 'game': '1'})
        self.assertEqual((data['i'], opened), (3, ['0', '1', '3']))
        self.assertTrue(self.found.failed(0))
        with mock.patch.object(self.page, 'play', side_effect=RuntimeError('down')):
            with self.assertRaisesRegex(RuntimeError, 'No working source'): self.page.play_auto({'i': 'auto'})


if __name__ == '__main__':
    unittest.main()
