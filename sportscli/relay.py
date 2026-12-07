"""Local, session-scoped HLS relay for players that serve image-wrapped segments."""
from __future__ import annotations
import concurrent.futures
import gzip
import hashlib
import http.client
import http.server
import io
import json
import secrets
import sys
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.error
import zlib

from . import merge, providers
from .live_rewind import RewindBuffer

UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'
MAX_SEGMENT = 24 * 1024 * 1024


class _Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Players drop kept-alive connections when they quit; that is not an error worth printing.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)): return
        super().handle_error(request, client_address)


class _Pool:
    """Keep-alive HTTP connections, so each segment skips a fresh TCP and TLS handshake."""
    def __init__(self, per_host=4, *, public_only=False):
        self.idle = {}; self.lock = threading.Lock(); self.per_host = per_host
        self.public_only = public_only
        self.context = None

    def _context(self):
        if self.context is None:
            with self.lock:
                if self.context is None:
                    self.context = ssl.create_default_context()
        return self.context

    def _take(self, key):
        with self.lock:
            connections = self.idle.get(key)
            return connections.pop() if connections else None

    def _give(self, key, connection):
        with self.lock:
            connections = self.idle.setdefault(key, [])
            if len(connections) < self.per_host: connections.append(connection); return
        connection.close()

    def request(self, url, headers, timeout, limit):
        for _ in range(6):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ('http', 'https') or not parts.hostname: raise ValueError('unsupported URL')
            if self.public_only and not providers.public_url(url, any_port=True, require_dns=True):
                raise ValueError('non-public URL rejected')
            key = (parts.scheme, parts.hostname, parts.port)
            target = (parts.path or '/') + ('?' + parts.query if parts.query else '')
            fresh = False
            while True:
                connection = None if fresh else self._take(key)
                if connection is None:
                    fresh = True
                    if parts.scheme == 'https':
                        connection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=self._context())
                    else:
                        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
                else:
                    connection.timeout = timeout
                    if connection.sock: connection.sock.settimeout(timeout)
                try:
                    connection.request('GET', target, headers=headers)
                    response = connection.getresponse()
                    data = response.read(limit + 1)
                except (http.client.HTTPException, OSError) as exc:
                    connection.close()
                    timed_out = isinstance(exc, (TimeoutError, socket.timeout))
                    # An idle keep-alive connection may have been closed by the server; that fails at once, never by timing out.
                    if not fresh and not timed_out: fresh = True; continue
                    if timed_out: raise TimeoutError(str(exc)) from exc
                    raise urllib.error.URLError(exc) from exc
                break
            if len(data) > limit or response.will_close: connection.close()
            else: self._give(key, connection)
            location = response.getheader('Location')
            if response.status in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location); continue
            if response.status >= 400:
                raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, io.BytesIO(data))
            return data
        raise urllib.error.URLError('too many redirects')

    def close(self):
        with self.lock:
            connections = [c for group in self.idle.values() for c in group]; self.idle.clear()
        for connection in connections: connection.close()


_POOL = _Pool(public_only=True)


def _request(url, headers, timeout, limit):
    return _POOL.request(url, headers, timeout, limit)


def _download(url, referer=None, timeout=15, limit=MAX_SEGMENT, *, headers=None, attempts=3):
    if headers is None:
        origin = urllib.parse.urlsplit(referer)
        headers = {'User-Agent': UA, 'Referer': referer, 'Origin': f'{origin.scheme}://{origin.netloc}', 'Accept':'*/*'}
    else:
        headers = {'User-Agent': UA, 'Accept': '*/*', **headers}
    for attempt in range(attempts):
        try:
            data = _request(url, headers, timeout, limit)
            break
        except urllib.error.HTTPError as exc:
            # A rejected playlist token is handled separately by Relay.get.
            if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == attempts - 1:
                raise
        time.sleep(.2 * (attempt + 1))
    if len(data) > limit: raise ValueError('response too large')
    return data


def _limited_gzip(data):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
        out = g.read(MAX_SEGMENT + 1)
    if len(out) > MAX_SEGMENT: raise ValueError('segment too large')
    return out


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p-a), abs(p-b), abs(p-c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def unwrap_segment(data):
    if data[:1] == b'\x47': return data
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        pos = 12
        while pos + 8 <= len(data):
            tag = data[pos:pos+4]; n = struct.unpack_from('<I', data, pos+4)[0]; pos += 8
            if pos + n > len(data): break
            if tag == b'EXIF' and data[pos:pos+1] == b'\x47': return data[pos:pos+n]
            pos += n + (n & 1)
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        pos, chunks, width, height, ctype = 8, [], 0, 0, 0
        while pos + 12 <= len(data):
            n = struct.unpack_from('>I', data, pos)[0]; tag = data[pos+4:pos+8]
            if n > len(data) - pos - 12: raise ValueError('invalid PNG')
            payload = data[pos+8:pos+8+n]; pos += n+12
            if tag == b'IHDR':
                width, height, depth, ctype, _, _, interlace = struct.unpack('>IIBBBBB', payload)
                if depth != 8 or ctype not in (2, 6) or interlace or width*height > 6_000_000:
                    raise ValueError('unsupported PNG format')
            elif tag == b'IDAT': chunks.append(payload)
            elif tag == b'tsDa':
                # StreamFree stores unmodified MPEG transport packets in a PNG chunk.
                if len(payload) < 377 or len(payload) % 188 or any(payload[i] != 0x47 for i in (0, 188, 376)):
                    raise ValueError('invalid transport stream in PNG')
                return payload
            elif tag == b'IEND':
                tail = data[pos:]
                if len(tail) > 188 and tail[0] == 0x47 and tail[188] == 0x47: return tail
                break
        if not width or not height or not chunks: raise ValueError('incomplete PNG')
        bpp = 4 if ctype == 6 else 3; stride = width*bpp
        if (stride+1)*height > MAX_SEGMENT: raise ValueError('PNG too large')
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b''.join(chunks), (stride+1)*height+1)
        if len(raw) != (stride+1)*height: raise ValueError('invalid PNG data')
        rgb = bytearray(); prev = bytearray(stride); pos = 0
        for _ in range(height):
            filt = raw[pos]; pos += 1; row = bytearray(raw[pos:pos+stride]); pos += stride
            if filt:
                for i, val in enumerate(row):
                    a = row[i-bpp] if i >= bpp else 0
                    b = prev[i]
                    c = prev[i-bpp] if i >= bpp else 0
                    if filt == 1: val += a
                    elif filt == 2: val += b
                    elif filt == 3: val += (a+b)//2
                    elif filt == 4: val += _paeth(a,b,c)
                    else: raise ValueError('invalid PNG filter')
                    row[i] = val & 255
            if bpp == 3: rgb.extend(row)
            else:
                for i in range(0, len(row), 4): rgb.extend(row[i:i+3])
            prev = row
        if not rgb.startswith(b'TIKTIKPX') or len(rgb) < 12: raise ValueError('PNG has no transport stream')
        n = struct.unpack_from('>I', rgb, 8)[0]
        if n < 1 or n > len(rgb)-12: raise ValueError('invalid image payload length')
        data = _limited_gzip(bytes(rgb[12:12+n]))
    else:
        i = data.find(b'TIKTIKRAW')
        if i >= 0: data = data[i+9:]
        else:
            i = data.find(b'TIKTIKTSGZ')
            if i >= 0: data = _limited_gzip(data[i+10:])
    if len(data) < 189 or data[0] != 0x47 or data[188] != 0x47:
        raise ValueError('invalid transport stream')
    return data


def _media(data):
    """Unwrap image-wrapped transport streams; pass other media through unchanged."""
    if data[:1] == b'\x47': return data
    if data.lstrip()[:1] == b'<': raise ValueError('received a web page instead of media')
    try: return unwrap_segment(data)
    except ValueError:
        if data.startswith((b'\x89PNG', b'RIFF')): raise
        return data


class Merged:
    """Download live segments ahead of the player and fail over between equivalent sources."""
    IDLE = 45          # stop downloading when the player has not asked for a playlist
    SAME_CLOCK = 90    # transport-stream timestamps this close are one encoder's clock, which realigns exactly
    CACHE_BYTES = 192 * 1024 * 1024
    RETURN_AFTER = 30  # seconds the chosen source must stay healthy before playback returns to it
    PREPARE_WAIT = 6   # seconds a backup's playlist may take before playback starts without it
    LAG_MEMORY = 300   # seconds a source left for being too slow is not switched back to for speed
    HEDGE_MIN = 1.0    # minimum wait before racing a mirror or backup on a slow segment
    HEDGE_MAX = 2.5    # maximum wait before racing a mirror on a slow segment

    def __init__(self, relay, sid, sources, heights=None):
        self.relay, self.sid = relay, sid
        heights = list(heights) if heights is not None else [None] * len(sources)
        # Each source: page URL, headers, resolved media playlist URL, last playlist, health.
        self.sources = [{'url':url, 'headers':headers or {}, 'media':None, 'playlist':None,
                         'height':heights[i] if i < len(heights) and heights[i] else None, 'variants':None,
                         'advanced':time.monotonic(), 'newest':None, 'failures':0,
                         'pace':[], 'lagging':None, 'up':None, 'checked':None,
                         'key_url':None, 'key_iv':None, 'key_source':None,
                         'init_url':None, 'init_source':None} for i, (url, headers) in enumerate(sources)]
        self.active = 0
        self.timeline = merge.Timeline()
        self.cache = {}; self.cache_bytes = 0
        self.lock = threading.Condition()
        self.stopped = threading.Event()
        self.requested = time.monotonic()
        self.thread = None
        self.error = None
        self.switches = 0
        self.failed = {}
        self.loads = {}  # source index -> pending playlist load
        self.exact = set()  # sources whose timestamps matched the chosen source's, so switching back is exact
        self.clock_offset = {}  # backup index -> (primary_pts - backup_pts) % (1 << 33) for different encoders
        self.kept = list(range(len(sources)))  # which of the offered sources survived prepare, in order
        self.loader = concurrent.futures.ThreadPoolExecutor(max_workers=len(sources) + 4)
        self.hedge_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        self.return_probe = None
        self.rewind = None

    def fetch(self, url, headers, timeout, limit=MAX_SEGMENT, attempts=2):
        if url.startswith(self.relay.base + '/'):
            # Wrapped and tokenized sources already live in this relay.
            return self.relay.get(url[len(self.relay.base):])[0]
        return _download(url, headers=headers, timeout=timeout, limit=limit, attempts=attempts)

    def load(self, index):
        source = self.sources[index]
        timeout = 6 if source['playlist'] is None else max(3, min(8, source['playlist'].target))
        for _ in range(2):
            url = source['media'] or source['url']
            text = self.fetch(url, source['headers'], timeout, limit=1_000_000).decode('utf8', 'replace')
            variants = merge.parse_variants(text, url)
            if variants is None:
                source['media'] = url
                playlist = merge.parse_media(text, url)
                break
            source['variants'] = variants
            target_height = self.sources[0]['height'] if index else None
            height, _, variant = merge.choose_variant(variants, target_height)
            if height: source['height'] = height
            source['media'] = variant
        else:
            raise merge.Unsupported('nested master playlists')
        if playlist.endlist: raise merge.Unsupported('not a live playlist')
        newest = playlist.segments[-1].seq if playlist.segments else None
        if newest != source['newest']: source['advanced'] = time.monotonic(); source['newest'] = newest
        source['playlist'] = playlist; source['failures'] = 0; source['checked'] = time.monotonic()
        self.register(index, url, playlist)
        return playlist

    def register(self, index, url, playlist):
        """Point this source's key and init section at the relay, once each."""
        source = self.sources[index]
        key = playlist.key or {}
        uri = key.get('URI')
        source['key_url'] = self.resource(urllib.parse.urljoin(url, uri) if uri else None, source, '/resource/', 'key')
        source['key_iv'] = key.get('IV')
        source['init_url'] = self.resource(playlist.init, source, '/init/', 'init')
        if index == self.active and (playlist.key or playlist.init):
            self.disable_rewind()

    def resource(self, target, source, route, kind):
        """Local URL for a key or init section, or None when it cannot be fetched.

        A key that cannot be read would leave the player with an undecryptable
        playlist, so a failure falls back to the source's plain output."""
        if not target: return None
        if source[kind + '_source'] == target: return source[kind + '_url']
        referer = source['headers'].get('Referer')
        try: _download(target, referer, timeout=10, limit=8 * 1024 * 1024)
        except (OSError, ValueError, urllib.error.URLError):
            source[kind + '_source'], source[kind + '_url'] = None, None
            return None
        source[kind + '_source'] = target
        source[kind + '_url'] = self.relay.base + route + self.relay.keep(self.sid, target, referer)
        return source[kind + '_url']

    def healthy(self, index):
        source = self.sources[index]; playlist = source['playlist']
        if playlist is None or source['failures'] >= 2: return False
        # Fail over before the player's buffer runs out; a healthy backup makes switching cheap.
        # A backup is judged as of its last reload: a slow download on the active source can hold up
        # reloads for longer than the window, and a backup must not look stalled for that.
        seen = time.monotonic() if index == self.active else source['checked']
        return seen - source['advanced'] < max(3, 1.5 * playlist.target + .5)

    def prepare(self):
        """Check each source once; return how many can be merged. The primary must work.

        A backup is optional, so its playlist gets PREPARE_WAIT seconds from the start and no more:
        a slow one must not delay a primary that is ready to play."""
        started = time.monotonic()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(self.sources))
        try:
            loads = [pool.submit(self._try_load, index) for index in range(len(self.sources))]
            if not loads[0].result(): return 0
            concurrent.futures.wait(loads[1:], timeout=max(0, started + self.PREPARE_WAIT - time.monotonic()))
            usable = [0] + [index for index, load in enumerate(loads) if index and load.done() and load.result()]
        finally:
            pool.shutdown(wait=False)
        primary_height = self.sources[0]['height']
        if primary_height:
            for index in list(usable[1:]):
                source = self.sources[index]
                if source['variants']:
                    height, _, variant = merge.choose_variant(source['variants'], primary_height)
                    if variant != source['media']:
                        source['media'] = variant
                        if height: source['height'] = height
                        if not self._try_load(index): usable.remove(index)
        if len(usable) > 2: usable = [0, self.best_backup(usable)]
        self.sources, self.kept = [self.sources[i] for i in usable], usable
        return len(self.sources)

    def best_backup(self, usable):
        """Of several working backups, the first that lines up with the primary, else the first.

        Sources from different encoders share no clock or segment names, so switching to them replays
        or skips seconds; one that lines up resumes exactly where the primary stopped. Playlists settle
        most pairs for free; the rest need a segment each, downloaded together, the primary's once."""
        main = self.sources[0]
        verdicts = {index: self.shares_timeline(main, self.sources[index]) for index in usable[1:]}
        settled = next((index for index in usable[1:] if verdicts[index]), None)
        unknown = [index for index in usable[1:] if verdicts[index] is None and (settled is None or index < settled)]
        if unknown:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(unknown) + 1) as pool:
                clock, *others = pool.map(self.clock, [main] + [self.sources[index] for index in unknown])
            for index, other in zip(unknown, others):
                verdicts[index] = None not in (clock, other) and abs(merge.pts_seconds(clock, other)) <= self.SAME_CLOCK
        return next((index for index in usable[1:] if verdicts[index]), usable[1])

    @staticmethod
    def shares_timeline(main, other):
        """Whether two playlists show one timeline: True or False when they say, None when only their media can."""
        a, b = main['playlist'].segments, other['playlist'].segments
        if not a or not b: return False
        if {s.name for s in a} & {s.name for s in b}: return True
        if a[-1].pdt is not None and b[-1].pdt is not None: return abs(a[-1].pdt - b[-1].pdt) <= 30
        return None

    def clock(self, source):
        """The first timestamp of a source's newest segment, or None when it cannot be read."""
        try: return merge.first_pts(_media(self.fetch(source['playlist'].segments[-1].url, source['headers'], 15)))
        except (OSError, ValueError, urllib.error.URLError): return None

    def _try_load(self, index):
        try: self.load(index); return True
        except (OSError, ValueError, UnicodeError, urllib.error.URLError): return False

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive(): return
            self.requested = time.monotonic(); self.error = None
            self.thread = threading.Thread(target=self.run, daemon=True); self.thread.start()

    def stop(self):
        self.stopped.set()
        self.disable_rewind()
        self.loader.shutdown(wait=False)
        self.hedge_pool.shutdown(wait=False)

    def disable_rewind(self):
        with self.lock:
            history, self.rewind = self.rewind, None
        if history is not None:
            history.close()

    def switch(self, reason):
        now = time.monotonic()
        if reason == 'falling behind': self.sources[self.active]['lagging'] = now
        for offset in range(1, len(self.sources)):
            candidate = (self.active + offset) % len(self.sources)
            # A slow source still beats a stalled one, but leaving one slow source for another gains nothing.
            if self.healthy(candidate) and not (reason == 'falling behind' and self.lagged(candidate, now)):
                if self.active == 0: self.sources[0]['up'] = None
                self.active = candidate; self.switches += 1; self.sources[candidate]['pace'] = []
                return True
        return False

    def backup_ready(self):
        return any(self.healthy(index) for index in range(len(self.sources)) if index != self.active)

    def lagged(self, index, now):
        lagging = self.sources[index]['lagging']
        return lagging is not None and now - lagging < self.LAG_MEMORY

    def lower_quality(self, index):
        main_height, other_height = self.sources[0]['height'], self.sources[index]['height']
        return bool(main_height and other_height and other_height < main_height)

    def _download_primary(self, segment):
        started = time.monotonic()
        timeout = max(1, min(15, segment.duration))
        try:
            data = _media(self.fetch(segment.url, self.sources[0]['headers'], timeout, attempts=1))
        except (OSError, ValueError, urllib.error.URLError):
            return None
        return data if time.monotonic() - started <= segment.duration / 1.2 else None

    def probe_primary(self, segment, *, expected_pts=None, segments=None):
        data = self._download_primary(segment)
        if data is None: return None
        if expected_pts is not None and segments:
            measured = merge.first_pts(data)
            if measured is not None and abs(merge.pts_seconds(expected_pts, measured)) <= self.SAME_CLOCK:
                position = segments.index(segment)
                best = merge.realign(segments, position, measured, expected_pts)
                if best >= len(segments): return 'wait'
                if best != position:
                    target = segments[best]
                    data = self._download_primary(target)
                    return (target, data) if data is not None else None
        return segment, data

    def verified_return(self, chosen, backup, now):
        """Prepare the original feed's next segment while the backup keeps playing."""
        playlists = (chosen['playlist'], backup['playlist'])
        if any(p is None for p in playlists) or chosen['init_url'] != backup['init_url']: return None
        next_segment, discontinuity, mode, expected_pts = self.timeline.next_by_name(playlists[0]), False, 'name', None
        if next_segment is None:
            next_segment, discontinuity, mode = self.timeline.next_by_program_date(playlists[0]), True, 'pdt'
        if next_segment is None and (self.active in self.exact or self.lower_quality(self.active)):
            plan = self.timeline.plan(0, playlists[0])
            if plan:
                next_segment, discontinuity = plan[0][0], True
                if self.timeline.end_pts is not None:
                    if self.active in self.exact:
                        expected_pts = self.timeline.end_pts
                    elif self.active in self.clock_offset:
                        expected_pts = (self.timeline.end_pts + self.clock_offset[self.active]) % (1 << 33)
                mode = 'pts' if expected_pts is not None else 'quality'
        if self.return_probe is None:
            if next_segment is None: return None
            segments = playlists[0].segments if expected_pts is not None else None
            self.return_probe = (mode, next_segment, discontinuity, self.timeline.last,
                                 self.loader.submit(self.probe_primary, next_segment,
                                                    expected_pts=expected_pts, segments=segments))
        probe_mode, segment, probe_disc, anchor, result = self.return_probe
        if probe_mode in ('name', 'pdt'):
            matches = next_segment is not None and (segment.seq, segment.url) == (next_segment.seq, next_segment.url)
        else:
            matches = self.timeline.last is anchor
        # Both feeds can publish at once. Give the preferred download a fraction of a buffered segment.
        buffered = len(self.timeline.entries) >= self.timeline.start
        wait = min(.5, segment.duration / 8) if matches and buffered else 0
        try: outcome = result.result(timeout=wait)
        except concurrent.futures.TimeoutError: return None
        self.return_probe = None
        if outcome == 'wait': return None
        if outcome and matches:
            chosen_segment, data = outcome
            return chosen_segment, data, probe_disc
        chosen['up'] = now
        return None

    def steer(self):
        """Leave a stalled source or one slower than real time; return to the chosen source once it is steady again."""
        now = time.monotonic()
        chosen, source = self.sources[0], self.sources[self.active]
        chosen['up'] = (chosen['up'] or now) if self.healthy(0) else None
        if not self.healthy(self.active):
            self.switch('stalled')
        elif (len(source['pace']) == 2 and min(source['pace']) > .9) or (source['pace'] and source['pace'][-1] > 1.5):
            # Its playlist advances, so it looks healthy, but the player's buffer drains while it downloads.
            self.switch('falling behind')
        elif self.active != 0 and chosen['up'] is not None and now - chosen['up'] >= self.RETURN_AFTER:
            exact = self.active in self.exact and not self.lagged(0, now)
            prepared = None if exact else self.verified_return(chosen, source, now)
            if exact or prepared is not None:
                self.active = 0; self.switches += 1; chosen['pace'] = []
                if prepared is not None: chosen['lagging'] = None
                return prepared
        return None

    def run(self):
        while not self.stopped.is_set():
            if self.rewind is None and time.monotonic() - self.requested > self.IDLE: return
            started = time.monotonic()
            self.refresh()
            progressed = self.pump(self.steer())
            target = (self.sources[self.active]['playlist'] or merge.Playlist(4, [], False)).target
            if not progressed:
                pace = self.sources[self.active]['pace']
                wait_cap = min(1.5, target / 3) if pace and pace[-1] > .75 else min(3, target / 2)
                floor = .3 if pace and pace[-1] > .75 else .5
                self.stopped.wait(max(floor, wait_cap - (time.monotonic() - started)))

    def refresh(self):
        """Reload every playlist at once, waiting only for the active one; a hung backup must not hold up playback."""
        for index in range(len(self.sources)):
            if index not in self.loads or self.loads[index].done():
                self.loads[index] = self.loader.submit(self.load, index)
        playlist = self.sources[self.active]['playlist']
        # Waiting longer than the stall window would leave the backups' last updates looking stale too.
        if playlist is not None and self.backup_ready():
            wait_timeout = max(2.0, min(4.0, playlist.target * .65))
        else:
            wait_timeout = max(3, 1.5 * playlist.target + .5) if playlist else 8
        concurrent.futures.wait([self.loads[self.active]], timeout=wait_timeout)
        for index, future in list(self.loads.items()):
            if not future.done(): continue
            del self.loads[index]
            try:
                playlist = future.result()
                if index == self.timeline.last_source: self.timeline.observe(index, playlist)
            except (OSError, ValueError, UnicodeError, urllib.error.URLError):
                self.sources[index]['failures'] += 1

    def alternates(self, segment):
        for index, source in enumerate(self.sources):
            if index == self.active or not source['playlist']: continue
            for other in source['playlist'].segments:
                if other.name == segment.name: yield source, other.url

    def align(self, source, segments, plan):
        """Use transport-stream timestamps to resume exactly when both sources share a clock."""
        first = plan[0][0]
        try: data = _media(self.fetch(first.url, source['headers'], max(4, min(15, first.duration * 1.5))))
        except (OSError, ValueError, urllib.error.URLError): return plan, {}
        measured, expected = merge.first_pts(data), self.timeline.end_pts
        source_index = self.sources.index(source)
        target = expected
        if measured is None:
            return plan, {first.url: data}
        if abs(merge.pts_seconds(expected, measured)) <= self.SAME_CLOCK:
            self.exact.add(source_index)
        elif source_index == 0 and self.timeline.last_source in self.clock_offset:
            adjusted = (expected + self.clock_offset[self.timeline.last_source]) % (1 << 33)
            if abs(merge.pts_seconds(adjusted, measured)) > self.SAME_CLOCK:
                return plan, {first.url: data}
            target = adjusted
        else:
            # Unrelated encoders have unrelated clocks; remember the observed offset for a later return.
            if self.timeline.last_source == 0 and source_index != 0:
                self.clock_offset[source_index] = (expected - measured) % (1 << 33)
            return plan, {first.url: data}
        position = segments.index(first)
        best = merge.realign(segments, position, measured, target)
        if best >= len(segments): return [], {}
        aligned = [(segment, i == 0 or segment.discontinuity) for i, segment in enumerate(segments[best:])]
        return aligned, ({first.url: data} if best == position else {})

    def _fetch_one(self, owner, url, timeout, attempts):
        try:
            return _media(self.fetch(url, owner['headers'], timeout, attempts=attempts))
        except (OSError, ValueError, urllib.error.URLError):
            return None

    def _fetch_segment(self, source, segment, timeout):
        """Download one segment from source or its mirrors, racing a mirror if the active source stalls."""
        started = time.monotonic()
        candidates = [(source, segment.url), *self.alternates(segment)]
        if len(candidates) == 1:
            owner, url = candidates[0]
            attempts = 1 if self.backup_ready() else 2
            data = self._fetch_one(owner, url, timeout, attempts)
            return owner, data, time.monotonic() - started

        # Active source has at least one same-name mirror: hedge after a short wait so a hang never stalls playback.
        primary_fut = self.hedge_pool.submit(self._fetch_one, source, segment.url, timeout, 1)
        hedge = max(self.HEDGE_MIN, min(self.HEDGE_MAX, segment.duration * (.3 if source['pace'] and source['pace'][-1] > .75 else .45)))
        done, _ = concurrent.futures.wait([primary_fut], timeout=hedge)
        if primary_fut in done:
            data = primary_fut.result()
            if data is not None:
                return source, data, time.monotonic() - started
        mirror, mirror_url = candidates[1]
        mirror_fut = self.hedge_pool.submit(self._fetch_one, mirror, mirror_url, timeout, 1)
        inflight = {mirror_fut: (mirror, mirror_url)}
        if not primary_fut.done():
            inflight[primary_fut] = (source, segment.url)
        deadline = started + timeout
        while inflight and time.monotonic() < deadline:
            done, _ = concurrent.futures.wait(
                inflight, timeout=max(0.05, deadline - time.monotonic()),
                return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                cand_owner, _ = inflight.pop(fut)
                data = fut.result()
                if data is not None:
                    for other in inflight:
                        other.cancel()
                    return cand_owner, data, time.monotonic() - started
        for fut in inflight:
            fut.cancel()
        for owner, url in candidates[2:]:
            data = self._fetch_one(owner, url, timeout, 1)
            if data is not None:
                return owner, data, time.monotonic() - started
        return source, None, time.monotonic() - started

    def _speculative_backup(self):
        """Fetch the next aligned segment from a healthy backup while the active source hangs."""
        for index in range(len(self.sources)):
            if index == self.active or not self.healthy(index):
                continue
            backup = self.sources[index]
            playlist = backup['playlist']
            if not playlist:
                continue
            plan = self.timeline.plan(index, playlist)
            prefetched = {}
            if self.timeline.needs_alignment(index, plan):
                plan, prefetched = self.align(backup, playlist.segments, plan)
            if not plan:
                continue
            segment, discontinuity = plan[0]
            data = prefetched.get(segment.url)
            if data is None:
                timeout = max(4, min(15, segment.duration * 1.5))
                data = self._fetch_one(backup, segment.url, timeout, 1)
            if data is not None:
                return index, segment, discontinuity, data
        return None

    def pump(self, prepared=None):
        source = self.sources[self.active]
        if not source['playlist']: return False
        segments = source['playlist'].segments
        prefetched = {}
        if prepared is not None:
            segment, data, discontinuity = prepared
            plan, prefetched = [(segment, discontinuity)], {segment.url: data}
        else:
            plan = self.timeline.plan(self.active, source['playlist'])
            if self.timeline.needs_alignment(self.active, plan):
                plan, prefetched = self.align(source, segments, plan)
        batch = plan[:3]
        pending = {}
        if len(batch) > 1:
            for segment, _ in batch:
                if segment.url not in prefetched and segment.url not in pending:
                    timeout = max(4, min(15, segment.duration * 1.5))
                    pending[segment.url] = self.loader.submit(self._fetch_segment, source, segment, timeout)
        for index, (segment, discontinuity) in enumerate(batch):
            timeout = max(4, min(15, segment.duration * 1.5))
            data = prefetched.pop(segment.url, None)
            if data is not None:
                owner, elapsed, used_candidates = source, 0.0, False
            elif segment.url in pending:
                fut = pending.pop(segment.url)
                if not fut.done() and not list(self.alternates(segment)) and self.backup_ready():
                    hedge = max(self.HEDGE_MIN, min(self.HEDGE_MAX, segment.duration * .6))
                    done, _ = concurrent.futures.wait([fut], timeout=hedge)
                    if fut not in done:
                        spec_fut = self.hedge_pool.submit(self._speculative_backup)
                        done, _ = concurrent.futures.wait(
                            [fut, spec_fut], timeout=timeout,
                            return_when=concurrent.futures.FIRST_COMPLETED)
                        if spec_fut in done and spec_fut.result() is not None and not fut.done():
                            backup_idx, b_seg, b_disc, b_data = spec_fut.result()
                            fut.cancel()
                            for rem_seg, _ in batch[index + 1:]:
                                r_fut = pending.pop(rem_seg.url, None)
                                if r_fut is not None: r_fut.cancel()
                            if self.active == 0: self.sources[0]['up'] = None
                            self.active = backup_idx; self.switches += 1; self.sources[backup_idx]['pace'] = []
                            self._commit_segment(backup_idx, self.sources[backup_idx], b_seg, b_disc, b_data)
                            return True
                        spec_fut.cancel()
                owner, data, elapsed = fut.result()
                used_candidates = True
            else:
                if not list(self.alternates(segment)) and self.backup_ready():
                    fut = self.loader.submit(self._fetch_segment, source, segment, timeout)
                    hedge = max(self.HEDGE_MIN, min(self.HEDGE_MAX, segment.duration * .6))
                    done, _ = concurrent.futures.wait([fut], timeout=hedge)
                    if fut not in done:
                        spec_fut = self.hedge_pool.submit(self._speculative_backup)
                        done, _ = concurrent.futures.wait(
                            [fut, spec_fut], timeout=timeout,
                            return_when=concurrent.futures.FIRST_COMPLETED)
                        if spec_fut in done and spec_fut.result() is not None and not fut.done():
                            backup_idx, b_seg, b_disc, b_data = spec_fut.result()
                            fut.cancel()
                            for rem_seg, _ in batch[index + 1:]:
                                r_fut = pending.pop(rem_seg.url, None)
                                if r_fut is not None: r_fut.cancel()
                            if self.active == 0: self.sources[0]['up'] = None
                            self.active = backup_idx; self.switches += 1; self.sources[backup_idx]['pace'] = []
                            self._commit_segment(backup_idx, self.sources[backup_idx], b_seg, b_disc, b_data)
                            return True
                        spec_fut.cancel()
                    owner, data, elapsed = fut.result()
                else:
                    owner, data, elapsed = self._fetch_segment(source, segment, timeout)
                used_candidates = True
            if used_candidates and owner is source and data is not None:
                source['pace'] = (source['pace'] + [elapsed / max(.1, segment.duration)])[-2:]
            if data is None:
                for rem_seg, _ in batch[index + 1:]:
                    fut = pending.pop(rem_seg.url, None)
                    if fut is not None: fut.cancel()
                source['failures'] += 1
                if self.switch('segment failed'): return True
                attempts = self.failed.get(segment.url, 0) + 1
                self.failed = {segment.url: attempts}
                if attempts >= 2:
                    # Nowhere else to get it: drop one segment rather than freeze live playback.
                    with self.lock: self.timeline.skip(self.active, segment)
                    return True
                return False
            self._commit_segment(self.active, source, segment, discontinuity, data)
            if owner is not source:
                for rem_seg, _ in batch[index + 1:]:
                    fut = pending.pop(rem_seg.url, None)
                    if fut is not None: fut.cancel()
                # The active source's playlist still advances but its segments fail; follow the mirror that served this one.
                if self.active == 0: self.sources[0]['up'] = None
                self.active = self.sources.index(owner); self.switches += 1
                return True
        return bool(plan)

    def _commit_segment(self, source_index, source, segment, discontinuity, data):
        key = f'{self.timeline.next_seq}'
        with self.lock:
            self.timeline.commit(source_index, segment, discontinuity, key, merge.first_pts(data),
                                 source['key_url'], source['key_iv'])
            self.cache[key] = data; self.cache_bytes += len(data)
            history = self.rewind
            if history is not None and not history.add(self.timeline.next_seq - 1, key,
                                                       segment.duration, self.timeline.entries[-1][3], data):
                self.rewind = None
                history.close()
            self.failed = {}
            keep = self.timeline.keys()
            for old in [k for k in self.cache if k not in keep]:
                self.cache_bytes -= len(self.cache.pop(old))
            while self.cache_bytes > self.CACHE_BYTES and len(self.cache) > 1:
                self.cache_bytes -= len(self.cache.pop(next(iter(self.cache))))
            self.lock.notify_all()

    def playlist(self):
        self.requested = time.monotonic(); self.start()
        deadline = time.monotonic() + 20
        with self.lock:
            # Give the first request a short buffer instead of a single segment.
            while len(self.timeline.entries) < min(3, self.timeline.start) and time.monotonic() < deadline:
                if self.timeline.entries and time.monotonic() > deadline - 12: break
                self.lock.wait(.25)
            source = self.sources[self.active]
            return self.timeline.render(lambda key: f'{self.relay.base}/m/{self.sid}/{key}.ts',
                                        init_url=source['init_url']).encode()

    def rewind_playlist(self, mode):
        with self.lock:
            history = self.rewind
        if history is None:
            raise ValueError('rewind history unavailable')
        self.requested = time.monotonic()
        return history.playlist(lambda key: f'{self.relay.base}/m/{self.sid}/{key}.ts', mode).encode()

    def segment(self, key):
        self.requested = time.monotonic()
        with self.lock:
            data = self.cache.get(key)
            history = self.rewind
        if data is None and history is not None:
            return history.segment(key)
        if data is None: raise ValueError('segment expired')
        return data


class Relay:
    def __init__(self):
        self.sessions = {}; self.resources = {}; self.merged = {}; self.lock = threading.Lock()
        owner = self
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args): pass
            def do_GET(self):
                try:
                    content, kind = owner.get(self.path)
                    self.send_response(200); self.send_header('Content-Type', kind)
                    self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(content)))
                    self.end_headers(); self.wfile.write(content)
                except Exception as exc:
                    data = str(exc).encode('utf8','replace')[:300]
                    try:
                        self.send_response(502); self.send_header('Content-Type','text/plain')
                        self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError): pass
        self.http = _Server(('127.0.0.1',0),Handler)
        self.http.daemon_threads = True
        self.base = f'http://127.0.0.1:{self.http.server_port}'
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True); self.thread.start()

    def add(self, url, edge, channel, referer):
        sid = secrets.token_urlsafe(18)
        with self.lock:
            self.sessions[sid] = {'url':url, 'edge':edge, 'channel':channel, 'referer':referer,
                                  'token':'', 'expires':0, 'token_lock':threading.Lock(),
                                  'playlist_lock':threading.Lock(), 'cached_playlist':None,
                                  'cached_until':0}
        return self.base + '/playlist/' + sid + '.m3u8'

    def add_streamfree(self, url, referer, renew, initial_playlist=None):
        sid = secrets.token_urlsafe(18)
        with self.lock:
            self.sessions[sid] = {'url':url, 'referer':referer, 'renew':renew,
                                  'playlist_lock':threading.Lock(), 'cached_playlist':None,
                                  'cached_until':0, 'kind':'streamfree', 'initial_playlist':initial_playlist}
        return self.base + '/playlist/' + sid + '.m3u8'

    def keep(self, sid, target, referer):
        """Remember a remote resource under a session-scoped key and return that key."""
        key = hashlib.sha256((sid+target).encode()).hexdigest()[:32]
        with self.lock:
            if len(self.resources) > 4000: self.resources.clear()
            self.resources[key] = (target, referer)
        return key

    def rewrite_uri(self, tag, route, sid, session, base):
        """Point a tag's URI attribute at this relay; every other attribute is kept."""
        marker = 'URI="'
        start = tag.find(marker)
        if start < 0: return tag
        start += len(marker)
        end = tag.find('"', start)
        if end < 0: return tag
        target = urllib.parse.urljoin(base, tag[start:end])
        return tag[:start] + self.base + route + self.keep(sid, target, session['referer']) + tag[end:]

    def playlist_token(self, session):
        with session['token_lock']:
            if time.time() < session['expires']: return session['token']
            url = session['edge'] + '/api/playlist-token?' + urllib.parse.urlencode({'slug':session['channel']})
            data = json.loads(_download(url, session['referer'], limit=100_000))
            token = data.get('token')
            if not token: raise ValueError('playlist token unavailable')
            session['token'] = str(token); session['expires'] = time.time() + max(5, min(50, int(data.get('ttl') or 120)//2))
            return session['token']

    def get_playlist(self, sid, session):
        # Players may open the same playlist several times at once. Serializing
        # refreshes prevents one rejected token from invalidating a newer token
        # that another request is already using.
        with session['playlist_lock']:
            if session['cached_playlist'] is not None and time.monotonic() < session['cached_until']:
                return session['cached_playlist'], 'application/vnd.apple.mpegurl'
            src = session['url']
            text = session.pop('initial_playlist', None)
            if text is None:
                for attempt in range(3):
                    if session.get('kind') == 'streamfree':
                        playlist_url = src
                    else:
                        token = self.playlist_token(session)
                        query = urllib.parse.urlencode({'t':token, '_':int(time.time()*1000)})
                        playlist_url = src + ('&' if '?' in src else '?') + query
                    try:
                        text = _download(playlist_url, session['referer'], limit=1_000_000).decode('utf8')
                        break
                    except urllib.error.HTTPError as exc:
                        # Refresh a rejected, short-lived provider token.
                        if exc.code != 403 or attempt == 2:
                            raise
                        if session.get('kind') == 'streamfree':
                            src, headers = session['renew']()
                            session['url'] = src
                            session['referer'] = headers.get('Referer', session['referer'])
                        else:
                            with session['token_lock']:
                                session['expires'] = 0
                        time.sleep(.2 * (attempt + 1))
            if not text.lstrip().startswith('#EXTM3U'): raise ValueError('invalid playlist')
            # Encrypted segments are not transport streams, so they skip the image unwrapper.
            encrypted = any(line.startswith('#EXT-X-KEY:') and 'METHOD=NONE' not in line for line in text.splitlines())
            output = []
            for line in text.splitlines():
                if line.startswith('#EXT-X-KEY:'):
                    output.append(self.rewrite_uri(line, '/resource/', sid, session, src))
                elif line.startswith('#EXT-X-MAP'):
                    output.append(self.rewrite_uri(line, '/init/', sid, session, src))
                elif line and not line.startswith('#'):
                    target = urllib.parse.urljoin(src, line.strip())
                    route = '/raw/' if encrypted else '/segment/'
                    output.append(self.base+route+self.keep(sid, target, session['referer'])+'.ts')
                else: output.append(line)
            playlist = ('\n'.join(output)+'\n').encode()
            session['cached_playlist'] = playlist
            session['cached_until'] = time.monotonic() + 1.5
            return playlist, 'application/vnd.apple.mpegurl'

    def add_merged(self, sources, minimum=2, heights=None):
        """Serve live sources as one prefetched playlist; return (url, usable sources) or (None, usable)."""
        sid = secrets.token_urlsafe(18)
        session = Merged(self, sid, sources, heights=heights)
        usable = session.prepare()
        if usable < max(1, minimum):
            session.stop()
            return None, usable
        with self.lock: self.merged[sid] = session
        session.start()
        return self.base + '/m/' + sid + '.m3u8', usable

    def _merged_session(self, url):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ('http', 'https') or parsed.netloc != urllib.parse.urlsplit(self.base).netloc:
            return None
        prefix = urllib.parse.urlsplit(self.base).path.rstrip('/') + '/m/'
        if not parsed.path.startswith(prefix) or not parsed.path.endswith('.m3u8'):
            return None
        sid = parsed.path[len(prefix):-len('.m3u8')]
        session = self.merged.get(sid)
        return (sid, session) if session is not None else None

    def enable_rewind(self, url):
        """Attach one bounded history to an existing plain merged live session."""
        found = self._merged_session(url)
        if not found:
            return False
        _, session = found
        with session.lock:
            if session.stopped.is_set() or not session.sources:
                return False
            source = session.sources[session.active]
            if source['playlist'] is None or source['playlist'].key or source['playlist'].init:
                return False
            if session.rewind is None:
                try:
                    history = RewindBuffer()
                except OSError:
                    return False
                history.discontinuities_evicted = session.timeline.dropped_discontinuities
                for sequence, key, duration, discontinuity, *_ in session.timeline.entries:
                    data = session.cache.get(key)
                    if data is None or not history.add(sequence, key, duration, discontinuity, data):
                        history.close()
                        return False
                session.rewind = history
            session.requested = time.monotonic()
        session.start()
        return True

    def discard_merged(self, url):
        """Idempotently stop a local merged session and release its history."""
        found = self._merged_session(url)
        if not found:
            return False
        sid, session = found
        with self.lock:
            current = self.merged.get(sid)
            if current is not session:
                return False
            del self.merged[sid]
        session.stop()
        return True

    def kept(self, merged_url):
        """Positions, among the sources offered to add_merged, of the ones a merged stream uses."""
        session = self.merged.get(merged_url.rsplit('/', 1)[-1].removesuffix('.m3u8'))
        return session.kept if session else None

    def get(self, path):
        path = urllib.parse.urlsplit(path).path
        if path.startswith('/m/'):
            name = path[3:]
            if name.endswith('.m3u8') and '/' not in name:
                session = self.merged.get(name[:-5])
                if not session: raise ValueError('unknown stream')
                return session.playlist(), 'application/vnd.apple.mpegurl'
            sid, _, key = name.partition('/')
            session = self.merged.get(sid)
            if session and key in ('rewind.m3u8', 'oldest.m3u8'):
                return session.rewind_playlist(key[:-5]), 'application/vnd.apple.mpegurl'
            if session and key.endswith('.ts'): return session.segment(key[:-3]), 'video/mp2t'
            raise ValueError('unknown segment')
        if path.startswith('/playlist/') and path.endswith('.m3u8'):
            sid = path[len('/playlist/'):-len('.m3u8')]
            session = self.sessions.get(sid)
            if not session: raise ValueError('unknown stream')
            return self.get_playlist(sid, session)
        if path.startswith('/segment/') and path.endswith('.ts'):
            key = path[len('/segment/'):-3]
            resource = self.resources.get(key)
            if not resource: raise ValueError('unknown segment')
            return unwrap_segment(_download(*resource)), 'video/mp2t'
        if path.startswith('/raw/') and path.endswith('.ts'):
            resource = self.resources.get(path[len('/raw/'):-3])
            if not resource: raise ValueError('unknown segment')
            return _download(*resource), 'video/mp2t'
        if path.startswith(('/resource/', '/init/')):
            init = path.startswith('/init/')
            resource = self.resources.get(path.split('/', 2)[2])
            if not resource: raise ValueError('unknown resource')
            return _download(*resource), 'video/mp4' if init else 'application/octet-stream'
        raise ValueError('unknown path')

    def close(self):
        for session in list(self.merged.values()): session.stop()
        self.http.shutdown(); self.http.server_close()
