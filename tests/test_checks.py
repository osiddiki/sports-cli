import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sportscli import app as nba
from sportscli import checks


class Clock:
    def __init__(self): self.now = 1_000_000.0
    def __call__(self): return self.now


class CheckCacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, 'nested', 'checks.json')
        self.clock = Clock()
        self.feed = nba.Feed('Streamed', 'Server 1', url='https://example.com/live.m3u8?token=secret', kind='direct')

    def cache(self): return checks.CheckCache(self.path, clock=self.clock)

    def test_entry_is_kept_for_two_hours_across_restarts(self):
        first = self.cache(); first.put(self.feed, 'OK', 1080); first.save()
        self.clock.now += 2 * 3600 - 1
        entry = self.cache().get(self.feed)
        self.assertEqual((entry.status, entry.height), ('OK', 1080))
        self.clock.now += 2
        self.assertIsNone(self.cache().get(self.feed))

    def test_same_provider_and_label_in_two_games_do_not_share_results(self):
        other = nba.Feed('Streamed', 'Server 1', url='https://example.com/other-game.m3u8', kind='direct')
        cache = self.cache(); cache.put(self.feed, 'HTTP 404')
        self.assertEqual(cache.get(self.feed).status, 'HTTP 404')
        self.assertIsNone(cache.get(other))

    def test_saved_file_contains_no_url_and_is_owner_only(self):
        cache = self.cache(); cache.put(self.feed, 'OK', 720); cache.save()
        with open(self.path) as saved: text = saved.read()
        self.assertNotIn('example.com', text); self.assertNotIn('secret', text)
        self.assertEqual(os.stat(os.path.dirname(self.path)).st_mode & 0o777, 0o700)

    def test_unfinished_results_are_not_remembered(self):
        cache = self.cache()
        for status in ('?', 'checking'): cache.put(self.feed, status)
        self.assertIsNone(cache.get(self.feed))

    def test_corrupt_file_loads_empty(self):
        os.makedirs(os.path.dirname(self.path))
        for content in ('{not json', '[1, 2]', json.dumps({'x': {'status': 'OK'}})):
            with open(self.path, 'w') as out: out.write(content)
            cache = self.cache()
            self.assertIsNone(cache.get(self.feed))
            cache.put(self.feed, 'OK', None); cache.save()
            self.assertEqual(self.cache().get(self.feed).status, 'OK')


class ReopenSourcesTests(unittest.TestCase):
    def setUp(self):
        self.app = nba.App(None, {})
        self.addCleanup(self.app.close)
        self.app.mode = 'feeds'; self.app.feed_context = 'tv'
        self.app.show_failed = True  # these tests follow failed sources too; v shows them in the app
        self.calls = []
        self.lock = threading.Lock()
        self.results = {'low': 480, 'high': 1080, 'down': 404}

    def listing(self):
        return [nba.Feed('TV', name, url=f'https://example.com/{name}.m3u8', kind='direct') for name in ('down', 'low', 'high')]

    def probe(self, feed):
        with self.lock: self.calls.append(feed.label)
        height = self.results[feed.label]
        if height == 404:
            raise nba.urllib.error.HTTPError(feed.url, 404, 'Not Found', {}, None)
        return {'height': height}

    def open_sources(self, recheck=False):
        listing = self.listing()
        source = type('Channel', (), {'name': 'Example TV', 'sources': [type('S', (), dict(provider=f.source, label=f.label, url=f.url, kind=f.kind,
                                                                      headers={}, referer=''))() for f in listing]})()
        self.app.current_channel = source
        self.app.refresh_feeds(recheck=recheck)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.app.poll_feeds(); self.app.poll_auto_checks()
            statuses = [self.app.auto_checks.get(id(feed)) for feed in self.app.feeds]
            if self.app.feeds and all(status not in (None, 'checking') for status in statuses): break
            time.sleep(.01)
        return [(feed.label, self.app.auto_checks[id(feed)], self.app.auto_heights.get(id(feed)))
                for feed in self.app.visible_feeds()]

    def test_reopen_keeps_order_and_results_without_checking_again(self):
        with patch.object(nba, 'quick_probe_feed', side_effect=self.probe):
            first = self.open_sources()
            self.assertEqual(first, [('high', 'OK', 1080), ('low', 'OK', 480), ('down', 'HTTP 404', None)])
            self.assertEqual(sorted(self.calls), ['down', 'high', 'low'])
            self.calls.clear()
            self.assertEqual(self.open_sources(), first)
            self.assertEqual(self.calls, [])

    def test_a_reopened_list_shows_remembered_results_in_plain_words(self):
        with patch.object(nba, 'quick_probe_feed', side_effect=self.probe):
            self.open_sources(); self.open_sources()
        screen = FakeScreen()
        self.app.scr = screen
        with patch.object(nba.time, 'time', return_value=time.time() + 40 * 60): self.app.render()
        text = '\n'.join(screen.lines)
        self.assertIn('OK', text); self.assertIn('Not working', text)
        self.assertIn('Offline right now. Pick another stream.', text)
        self.assertNotIn('HTTP 404 40m', text)

    def test_r_rechecks_every_source(self):
        with patch.object(nba, 'quick_probe_feed', side_effect=self.probe):
            self.open_sources(); self.calls.clear()
            self.results['high'] = 404
            self.app.handle_key(ord('r'), 'r')
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and len(self.calls) < 3:
                self.app.poll_feeds(); self.app.poll_auto_checks(); time.sleep(.01)
            self.app.poll_auto_checks()
            self.assertEqual(sorted(self.calls), ['down', 'high', 'low'])
            self.assertEqual(self.open_sources()[-1][:2], ('high', 'HTTP 404'))

    def test_expired_result_is_checked_again(self):
        with patch.object(nba, 'quick_probe_feed', side_effect=self.probe):
            self.open_sources(); self.calls.clear()
            later = self.app.check_cache.clock() + checks.KEEP + 1
            self.app.check_cache.clock = lambda: later
            self.open_sources()
            self.assertEqual(sorted(self.calls), ['down', 'high', 'low'])


class ShortListTests(unittest.TestCase):
    """A long list shows every working stream, at least three, and a row that brings back the rest."""
    def test_three_streams_then_a_more_row_that_lists_the_rest_in_place(self):
        app = nba.App(FakeScreen(), {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_context = 'tv'
        app.current_channel = type('Channel', (), {'name': 'Example TV', 'sources': []})()
        app.feeds = [nba.Feed('Site', f'stream {n}', url=f'https://example.invalid/{n}.m3u8', kind='direct') for n in range(7)]
        for feed in app.feeds[:2]: app.auto_checks[id(feed)] = 'OK'
        app.render()
        screen = '\n'.join(app.scr.lines)
        self.assertIn('Stream 3', screen); self.assertNotIn('Stream 4', screen)
        self.assertIn('More streams (4)', screen)
        for _ in range(3): app.handle_key(nba.curses.KEY_DOWN, None)
        app.handle_key(10, '\n')
        self.assertEqual((app.mode, len(app.visible_feeds())), ('feeds', 7), 'Enter on More streams lists all, and plays nothing')
        self.assertEqual(app.fi, 3)
        app.render()
        self.assertIn('Stream 7', '\n'.join(app.scr.lines))

    def test_the_more_row_keeps_the_cursor_across_redraws(self):
        app = nba.App(FakeScreen(), {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_context = 'tv'
        app.current_channel = type('Channel', (), {'name': 'Example TV', 'sources': []})()
        app.feeds = [nba.Feed('Site', f'stream {n}', url=f'https://example.invalid/{n}.m3u8', kind='direct') for n in range(7)]
        for _ in range(3): app.handle_key(nba.curses.KEY_DOWN, None); app.render()
        self.assertEqual(app.fi, 3)
        self.assertIn('> More streams (4)', '\n'.join(app.scr.lines))

    def test_working_streams_are_never_hidden_behind_the_row(self):
        app = nba.App(FakeScreen(), {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_context = 'tv'
        app.feeds = [nba.Feed('Site', f'stream {n}', url=f'https://example.invalid/{n}.m3u8', kind='direct') for n in range(9)]
        for feed in app.feeds[:6]: app.auto_checks[id(feed)] = 'OK'
        self.assertEqual((len(app.visible_feeds()), app.more_streams()), (6, 3))
        app.action_current = (1, app.feed_generation, app.feeds[5], 'play')
        self.assertIn(app.feeds[5], app.visible_feeds(), 'a stream being opened stays listed')

    def test_four_streams_are_all_listed(self):
        app = nba.App(FakeScreen(), {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_context = 'tv'
        app.feeds = [nba.Feed('Site', f'stream {n}', url=f'https://example.invalid/{n}.m3u8', kind='direct') for n in range(4)]
        self.assertEqual(len(app.visible_feeds()), 4)
        self.assertEqual(app.more_streams(), 0)

class LateCheckTests(unittest.TestCase):
    def test_a_check_finishing_after_playback_keeps_the_playback_message(self):
        app = nba.App(FakeScreen(), {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_context = 'tv'; app.feed_generation = 1
        feed = nba.Feed('Site', 'one', url='https://example.invalid/1.m3u8', kind='direct')
        app.feeds = [feed]; app.auto_checks[id(feed)] = 'checking'
        app.message = 'Returned from mpv.'
        app.auto_queue.put((1, feed, 'OK', 720, 3))
        app.poll_auto_checks()
        self.assertEqual(app.message, 'Returned from mpv.')
        app.message = '1 streams found.'; app.auto_checks[id(feed)] = 'checking'
        app.auto_queue.put((1, feed, 'OK', 720, 3))
        app.poll_auto_checks()
        self.assertEqual(app.message, '1 working.')

class FakeScreen:
    def __init__(self): self.lines = []
    def getmaxyx(self): return 30, 120
    def erase(self): self.lines = []
    def clear(self): self.lines = []
    def addnstr(self, y, x, s, n, attr=0): self.lines.append(s[:n])
    def refresh(self): pass
    def redrawwin(self): pass


if __name__ == '__main__':
    unittest.main()


class PpvCheckTests(unittest.TestCase):
    """PPV sources are checked through the local helper once it is set up, so an HD one can rank first."""
    def test_ppv_is_checked_and_ranked_by_its_picture_when_the_helper_is_ready(self):
        app = nba.App(None, {}); self.addCleanup(app.close)
        app.mode = 'feeds'; app.feed_generation = 1
        ppv = nba.Feed('PPV', 'HD | Home', url='https://example.invalid/embed/nba/x', kind='ppv')
        other = nba.Feed('Site', 'stream', url='https://example.invalid/a.m3u8', kind='direct')
        app.feeds = [other, ppv]
        with patch.object(app, 'ppv_ready', return_value=True), \
             patch.object(app, 'resolve_feed', return_value=('http://127.0.0.1:38765/api/hls?u=x', {})), \
             patch.object(nba.grading, 'inspect_stream', return_value={'height': 1080, 'speed': 5}), \
             patch.object(nba, 'quick_probe_feed', return_value={'height': 540, 'speed': 6}), \
             patch.object(app.check_cache, 'get', return_value=None):
            app.start_auto_checks(1, app.feeds)
            for _ in range(100):
                app.poll_auto_checks()
                if all(app.auto_checks.get(id(f)) == 'OK' for f in app.feeds): break
                time.sleep(.02)
        self.assertEqual(app.auto_heights.get(id(ppv)), 1080)
        self.assertIs(app.visible_feeds()[0], ppv)

    def test_ppv_lookups_reach_the_helper_one_at_a_time(self):
        app = nba.App(None, {}); self.addCleanup(app.close)
        active, peak, lock = [0], [0], threading.Lock()
        def embed(url, data=None, timeout=None):
            with lock: active[0] += 1; peak[0] = max(peak[0], active[0])
            time.sleep(.05)
            with lock: active[0] -= 1
            return {'ok': True, 'proxiedUrl': 'http://127.0.0.1:38765/api/hls?u=x'}
        feeds = [nba.Feed('PPV', f'HD {n}', url=f'https://example.invalid/embed/{n}', kind='ppv') for n in range(4)]
        with patch.object(app, 'ensure_helper'), patch.object(nba, 'request', side_effect=embed), \
             patch.object(nba, 'check_playlist'), patch.object(nba.ppv, 'available', return_value=False):
            workers = [threading.Thread(target=app.resolve_feed, args=(feed,)) for feed in feeds]
            for worker in workers: worker.start()
            for worker in workers: worker.join(5)
        self.assertEqual(peak[0], 1)
