"""Offline tests for TV show discovery and hosted asset episode playback."""
from __future__ import annotations

import unittest
from unittest import mock

from sportscli import shows, tv, web


class HostedShowsTests(unittest.TestCase):
    def test_hosted_manifest_contains_episode_7(self):
        items = shows.hosted_episodes()
        self.assertEqual(len(items), 1)
        ep = items[0]
        self.assertEqual(ep.show, 'جو بچے ہیں سنگ سمیٹ لو')
        self.assertEqual((ep.season, ep.number), (1, 7))
        self.assertEqual(ep.title, 'بغاوت')
        self.assertEqual(ep.url, '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.mp4')
        self.assertEqual(ep.subtitles, '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.en.vtt')
        self.assertEqual(ep.label, 'جو بچے ہیں سنگ سمیٹ لو · S01E07 · بغاوت')

    def test_tv_show_channels_surfaces_hosted_episode(self):
        with mock.patch.object(shows, 'catalog', return_value=[]):
            channels = tv.show_channels()
        self.assertEqual(len(channels), 1)
        channel = channels[0]
        self.assertTrue(channel.featured)
        self.assertEqual(channel.group, 'shows')
        self.assertEqual(len(channel.sources), 1)
        self.assertEqual(channel.sources[0].kind, 'asset')
        self.assertEqual(channel.sources[0].url, '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.mp4')
        self.assertEqual(channel.sources[0].subs, '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.en.vtt')

    def test_web_play_returns_asset_url_and_subtitles(self):
        app_web = web.Web({'web_token': 'tok12345'}, 'tok12345', stateless=True, proxy_secret='0123456789abcdef')
        try:
            with mock.patch.object(shows, 'catalog', return_value=[]), \
                 mock.patch.object(tv, 'directory', return_value=(tv.show_channels(), [])):
                listed = app_web.channel_list()
                self.assertEqual(listed[0]['group'], 'shows')
                name = listed[0]['name']
                result = app_web.play({'channel': name, 'i': '0'})
                self.assertEqual(result['url'], '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.mp4')
                self.assertEqual(result['subtitles'], '/__cursor/assets/shows/all.the.love.our.hearts.carry.s01e07.1080p.en.vtt')
        finally:
            app_web.close()


if __name__ == '__main__':
    unittest.main()
