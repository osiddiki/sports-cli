import asyncio
import plistlib
import unittest
from types import SimpleNamespace

from sportscli import appletv


@unittest.skipUnless(appletv.available(), 'pyatv is not installed')
class LoadingScreenTests(unittest.TestCase):
    """A screen answers /playback-info with 500 while it opens the video; that is not a failure."""

    def run_wait(self, answers):
        from pyatv import exceptions
        from pyatv.protocols.airplay import player
        asked = []

        class Connection:
            async def get(self, path):
                asked.append(path)
                answer = answers.pop(0) if answers else 'gone'
                if answer == 500: raise exceptions.HttpError('Internal Server Error', 500)
                if answer == 'gone': raise exceptions.ConnectionLostError('closed')
                return SimpleNamespace(body=plistlib.dumps(answer, fmt=plistlib.FMT_BINARY),
                                       headers={'Content-Type': 'application/x-apple-binary-plist'})

        instance = player.AirPlayPlayer.__new__(player.AirPlayPlayer)
        instance.rtsp = SimpleNamespace(connection=Connection())
        original = asyncio.sleep
        async def no_wait(_seconds): await original(0)
        asyncio.sleep = no_wait
        try: asyncio.run(instance._wait_for_media_to_end())
        finally: asyncio.sleep = original
        return asked

    def test_two_500s_while_loading_then_playing_then_stopped_from_the_remote(self):
        asked = self.run_wait([500, 500, {'duration': 3490.0}, {'duration': 3490.0}, 'gone'])
        self.assertEqual(len(asked), 5, 'kept asking through the 500s until the screen stopped')

    def test_an_error_from_the_screen_is_reported(self):
        from pyatv import exceptions
        with self.assertRaises(exceptions.PlaybackError):
            self.run_wait([500, {'error': {'code': -11800, 'domain': 'AVFoundationErrorDomain'}}])


if __name__ == '__main__':
    unittest.main()
