"""Play a stream on an Apple TV (or another AirPlay screen) on the home network, straight from this computer.

The screen fetches the stream from this computer over the home network, so nothing goes through the
phone, the internet or a tunnel. It needs the optional `pyatv` package and a one-time pairing: the
screen shows a four-digit code, which the page sends back. The AirPlay session lasts as long as the
connection here stays open, so each playing screen keeps one connection on a background event loop.
"""
import asyncio
import json
import os
import pathlib
import threading

from . import app

try:
    import pyatv
    from pyatv import exceptions as atv_errors
    from pyatv.const import Protocol
except ImportError:  # optional: without it the page simply offers no screens
    pyatv = None

CREDENTIALS = app.CONFIG.with_name('airplay.json')
SCAN_SECONDS = 4
LOADING_POLLS = 20  # seconds a screen may take to start the video before we call it failed


def available():
    return pyatv is not None


def _patch_player():
    """pyatv stops at the first 500 from /playback-info, which a screen answers while it is still
    opening the video; stopping closes the connection, and the screen drops the video. Treat a 500
    as "not playing yet" and keep asking until it starts or LOADING_POLLS runs out."""
    from pyatv.protocols.airplay import player
    from pyatv.support.http import decode_bplist_from_body

    async def wait_for_media_to_end(self):
        attempts, started = LOADING_POLLS, False
        while True:
            try:
                resp = await self.rtsp.connection.get('/playback-info')
                parsed = decode_bplist_from_body(resp) if resp.body else {}
            except atv_errors.HttpError as exc:
                if getattr(exc, 'status_code', None) != 500: raise
                parsed = {}
            except (RuntimeError, atv_errors.ConnectionLostError):
                return  # stopped from the screen's own remote
            if 'error' in parsed:
                error = parsed['error']
                raise atv_errors.PlaybackError(f"the screen could not play it ({error.get('code', '?')})")
            if 'duration' in parsed:
                started, attempts = True, -1
            elif started or attempts < 0:
                return
            else:
                attempts -= 1
            await asyncio.sleep(1)

    player.AirPlayPlayer._wait_for_media_to_end = wait_for_media_to_end


if pyatv is not None:
    _patch_player()


class Screens:
    """AirPlay screens on the home network: list, pair once, play a URL, stop."""

    def __init__(self, path=CREDENTIALS):
        self.path = pathlib.Path(path)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name='airplay', daemon=True)
        self.thread.start()
        self.found = {}      # id -> pyatv config from the last scan
        self.pairings = {}   # id -> pairing waiting for its code
        self.sessions = {}   # id -> {'task', 'title', 'state', 'error'}

    def _run(self, coroutine, timeout=30):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def _saved(self):
        try: return json.loads(self.path.read_text())
        except (OSError, ValueError): return {}

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as out: json.dump(data, out)
        os.replace(temporary, self.path)

    # Listing --------------------------------------------------------------------------------------
    def list(self):
        """Screens that take AirPlay video, with whether each is paired and what it is playing."""
        found = self._run(self._scan())
        saved = self._saved()
        rows = []
        for ident, conf in found.items():
            session = self.sessions.get(ident) or {}
            rows.append({'id': ident, 'name': conf.name, 'paired': ident in saved,
                         'needs_pairing': self._needs_pairing(conf),
                         'playing': session.get('title') if session.get('state') == 'playing' else None,
                         'state': session.get('state'), 'error': session.get('error')})
        rows.sort(key=lambda row: (not row['paired'], row['name'].lower()))
        return rows

    async def _scan(self):
        configs = await pyatv.scan(self.loop, timeout=SCAN_SECONDS)
        saved = self._saved()
        missing = [entry['host'] for ident, entry in saved.items()
                   if entry.get('host') and ident not in {c.identifier for c in configs}]
        if missing:  # multicast can miss a screen that is there; ask the saved address directly
            configs += await pyatv.scan(self.loop, hosts=missing, timeout=SCAN_SECONDS)
        self.found = {conf.identifier: conf for conf in configs if conf.get_service(Protocol.AirPlay)}
        return self.found

    @staticmethod
    def _needs_pairing(conf):
        service = conf.get_service(Protocol.AirPlay)
        return bool(service) and service.pairing.name == 'Mandatory'

    def _config(self, ident):
        conf = self.found.get(ident)
        if conf is None:
            self._run(self._scan())
            conf = self.found.get(ident)
        if conf is None: raise KeyError('that screen is not on the network now')
        return conf

    # Pairing --------------------------------------------------------------------------------------
    def pair_start(self, ident):
        """Ask the screen to show its code."""
        conf = self._config(ident)
        async def begin():
            old = self.pairings.pop(ident, None)
            if old: await old.close()
            pairing = await pyatv.pair(conf, Protocol.AirPlay, self.loop)
            await pairing.begin()
            self.pairings[ident] = pairing
        self._run(begin())

    def pair_finish(self, ident, code):
        pairing = self.pairings.pop(ident, None)
        if pairing is None: raise KeyError('ask the screen for a code first')
        digits = ''.join(ch for ch in str(code) if ch.isdigit())
        if len(digits) != 4: raise ValueError('the code on the screen has four digits')
        async def finish():
            try:
                pairing.pin(int(digits))
                await pairing.finish()
                return pairing.service.credentials if pairing.has_paired else None
            finally:
                await pairing.close()
        credentials = self._run(finish())
        if not credentials: raise ValueError('the screen did not accept that code; ask for a new one')
        conf = self._config(ident)
        saved = self._saved()
        saved[ident] = {'name': conf.name, 'host': str(conf.address), 'airplay': credentials}
        self._save(saved)

    # Playing --------------------------------------------------------------------------------------
    def play(self, ident, url, title='', position=0.0):
        """Start `url` on the screen and return; the session runs until it ends or stop() is called."""
        conf = self._config(ident)
        entry = self._saved().get(ident)
        if self._needs_pairing(conf) and not entry: raise PermissionError('pair this screen first')
        if entry:
            for protocol in (Protocol.AirPlay, Protocol.RAOP):
                service = conf.get_service(protocol)
                if service: service.credentials = entry['airplay']
        self.stop(ident)
        session = {'title': title, 'state': 'starting', 'error': None}
        async def run():
            device = None
            try:
                device = await pyatv.connect(conf, self.loop)
                session['state'] = 'playing'
                await device.stream.play_url(url, position=position)
                session['state'] = 'ended'
            except asyncio.CancelledError:
                session['state'] = 'stopped'
                raise
            except Exception as exc:
                session['state'], session['error'] = 'failed', str(exc) or type(exc).__name__
            finally:
                if device: device.close()
        session['task'] = asyncio.run_coroutine_threadsafe(run(), self.loop)
        self.sessions[ident] = session

    def stop(self, ident):
        session = self.sessions.pop(ident, None)
        if session and not session['task'].done():
            self.loop.call_soon_threadsafe(session['task'].cancel)

    def close(self):
        for ident in list(self.sessions): self.stop(ident)
        self.loop.call_soon_threadsafe(self.loop.stop)
