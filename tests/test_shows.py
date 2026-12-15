"""TV shows kept on disk: the names parsed from release files, the catalog, and the TV rows."""
import json
import os
import pathlib
import tempfile
import unittest

from sportscli import shows, tv

EPISODE = 'All.The.Love.Our.Hearts.Carry.S01E02.Affection.1080p.NF.WEB-DL.DDP5.1.HEVC-KIN.mkv'
SUBTITLES = 'All.The.Love.Our.Hearts.Carry.S01E02.Affection.1080p.en.vtt'
URDU = {'shows': {'All The Love Our Hearts Carry': 'جو بچے ہیں سنگ سمیٹ لو'}, 'episodes': {'S01E02': 'محبت'}}


class FolderCase(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(tempfile.mkdtemp(prefix='shows-'))
        previous = os.environ.get('SPORTS_SHOWS_DIR')
        os.environ['SPORTS_SHOWS_DIR'] = str(self.folder)
        shows._cache.clear()
        self.addCleanup(shows._cache.clear)
        self.addCleanup(lambda: os.environ.pop('SPORTS_SHOWS_DIR', None) if previous is None
                        else os.environ.__setitem__('SPORTS_SHOWS_DIR', previous))

    def write(self, name, body='', **extra):
        (self.folder / name).write_text(json.dumps(extra, ensure_ascii=False) if extra else body, encoding='utf-8')


class ParseTests(FolderCase):
    def test_release_name_keeps_show_episode_and_title(self):
        self.assertEqual(shows.parse(pathlib.Path(EPISODE)), ('All The Love Our Hearts Carry', 1, 2, 'Affection'))

    def test_name_without_an_episode_tag_is_ignored(self):
        self.assertIsNone(shows.parse(pathlib.Path('All.The.Love.Our.Hearts.Carry.1080p.mkv')))

    def test_urdu_audio_tag_is_not_part_of_the_title(self):
        self.assertEqual(shows.parse(pathlib.Path(
            'All.The.Love.Our.Hearts.Carry.S01E06.Restlessness.1080p.NF.WEB-DL.Urdu.DD+5.1.HEVC-KIN.mkv')),
            ('All The Love Our Hearts Carry', 1, 6, 'Restlessness'))


class CatalogTests(FolderCase):
    def test_one_episode_keeps_the_subtitle_beside_it(self):
        self.write(EPISODE); self.write(SUBTITLES, 'WEBVTT')
        episode = shows.catalog()[0].episodes[0]
        self.assertEqual((episode.season, episode.number, episode.title), (1, 2, 'Affection'))
        self.assertEqual(episode.subtitle.name, SUBTITLES)

    def test_mp4_wins_over_mkv_for_the_same_episode(self):
        self.write(EPISODE); self.write(EPISODE.replace('.mkv', '.mp4'))
        self.assertEqual(shows.catalog()[0].episodes[0].path.suffix, '.mp4')

    def test_mp4_prefers_a_webvtt_subtitle(self):
        self.write(EPISODE); self.write(SUBTITLES, 'WEBVTT'); self.write(SUBTITLES.replace('.vtt', '.srt'))
        self.assertEqual(shows.catalog()[0].episodes[0].subtitle.name, SUBTITLES)

    def test_titles_file_renames_the_series_and_its_episodes(self):
        self.write(EPISODE); self.write('titles.json', **URDU)
        episode = shows.catalog()[0].episodes[0]
        self.assertEqual(episode.show, 'جو بچے ہیں سنگ سمیٹ لو')
        self.assertEqual(episode.label, 'جو بچے ہیں سنگ سمیٹ لو · S01E02 · محبت')

    def test_relative_and_resolve_stay_inside_the_folder(self):
        self.write(EPISODE)
        self.assertEqual(shows.relative(self.folder / EPISODE), EPISODE)
        self.assertEqual(shows.resolve(EPISODE), (self.folder / EPISODE).resolve())
        self.assertIsNone(shows.resolve('../outside.mkv'))


class TvRowTests(FolderCase):
    def test_episodes_become_featured_rows_before_live_channels(self):
        self.write(EPISODE); self.write(SUBTITLES, 'WEBVTT')
        rows = tv.show_channels()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].group, 'shows')
        self.assertTrue(rows[0].featured)
        self.assertEqual(rows[0].sources[0].kind, 'file')
        self.assertTrue(rows[0].sources[0].subs.endswith('.en.vtt'))
        self.assertTrue(tv.matches(rows[0], 'affection'))


if __name__ == '__main__':
    unittest.main()
