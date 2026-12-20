"""Local, session-scoped HLS relay for players that serve image-wrapped segments."""
from __future__ import annotations
import concurrent.futures
import errno
import gzip
import hashlib
import http.client
import http.server
import io
import json
import math
import os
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

from . import telemetry, audiosync, merge, providers
from .live_rewind import RewindBuffer

UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'
MAX_SEGMENT = 24 * 1024 * 1024
PROBE_BYTES = 128 * 1024  # enough of a segment for its first video timestamp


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
                    context = ssl.create_default_context()
                    # http.client sets these on its own default context; some CDNs (StreamFree's
                    # segment host) answer 403 without the HTTP/1.1 ALPN hint.
                    context.set_alpn_protocols(['http/1.1'])
                    if context.post_handshake_auth is not None:
                        context.post_handshake_auth = True
                    self.context = context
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


def _download(url, referer=None, timeout=15, limit=MAX_SEGMENT, *, headers=None, attempts=3, truncate=False):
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
    if len(data) > limit:
        if not truncate: raise ValueError('response too large')
        data = data[:limit]
    return data


def is_resolver_url(url, resolver):
    if not resolver: return False
    try:
        parts = urllib.parse.urlsplit(url)
        base = urllib.parse.urlsplit(resolver)
        local_hosts = ('127.0.0.1', 'localhost')
        return (base.scheme == parts.scheme == 'http' and base.hostname in local_hosts and parts.hostname in local_hosts
                and parts.username is None and parts.password is None and base.port is not None and parts.port == base.port)
    except ValueError:
        return False


def fetch_resolver(url, resolver, headers, timeout=20, limit=MAX_SEGMENT, attempts=2):
    """Read PPV media from the configured loopback helper or a public redirect."""
    for attempt in range(max(1, attempts)):
        current = url
        for _ in range(6):
            if not is_resolver_url(current, resolver):
                if providers.public_url(current, any_port=True, require_dns=True):
                    return _download(current, headers=headers, timeout=timeout, limit=limit, attempts=attempts)
                raise ValueError('non-public proxy target rejected')
            parts = urllib.parse.urlsplit(current)
            target = (parts.path or '/') + ('?' + parts.query if parts.query else '')
            request_headers = {'User-Agent': UA, 'Accept': '*/*', 'Host': parts.netloc, **(headers or {})}
            connection = http.client.HTTPConnection('127.0.0.1', parts.port, timeout=timeout)
            try:
                connection.request('GET', target, headers=request_headers)
                response = connection.getresponse()
                data = response.read(limit + 1)
                status, location = response.status, response.getheader('Location')
            except (http.client.HTTPException, OSError) as exc:
                timed_out = isinstance(exc, (TimeoutError, socket.timeout))
                if attempt < attempts - 1 and (not timed_out or timeout <= 6):
                    break
                raise
            finally:
                connection.close()
            if len(data) > limit:
                raise ValueError('response too large')
            if status in (301, 302, 303, 307, 308) and location:
                current = urllib.parse.urljoin(current, location)
                continue
            if status >= 400:
                if status in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                    break
                raise ValueError(f'helper returned HTTP {status}')
            return data
        else:
            raise ValueError('too many redirects')
        time.sleep(.2 * (attempt + 1))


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
        if not rgb.startswith(b'TIKTIKPX') or len(rgb) < 12:
            # Pitsport's player stores transport packets in a KWP1 container inside the pixels.
            if rgb.startswith(b'KWP1') and len(rgb) >= 8:
                n = struct.unpack_from('>I', rgb, 4)[0]
                if n < 1 or n > len(rgb) - 8: raise ValueError('invalid image payload length')
                data = bytes(rgb[8:8+n])
            else:
                raise ValueError('PNG has no transport stream')
        else:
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
    if data[:1] == b'\x47':
        if len(data) < 188 or (len(data) >= 376 and data[188] != 0x47):
            raise ValueError('invalid or truncated transport stream')
        tail = len(data) % 188
        return data[:-tail] if tail else data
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
    RETURN_AFTER = 90  # seconds both feeds must be steady before playback returns to the chosen source
    SHORT_SEGMENT = .6  # video under this share of the listed duration: list the measured duration instead
    MAX_RETURNS = 1  # automatic returns to the chosen source per session, so a flaky primary cannot bounce playback
    PREPARE_WAIT = 1   # seconds a backup's playlist may take before playback starts without it
    PROBE_WAIT = 0.5  # seconds spent reading one segment from each backup to rank it by clock
    PRIMARY_TIMEOUT = 2.0  # seconds the chosen source's playlist gets before a backup can take over
    LAG_MEMORY = 300   # seconds a source left for being too slow is not switched back to for speed
    HEDGE_MIN = 1.0    # minimum wait before racing a mirror or backup on a slow segment
    HEDGE_MAX = 2.5    # maximum wait before racing a mirror on a slow segment
    CROSS_HEDGE_SCALE = 0.95  # fraction of segment duration before racing a different-encoder backup
    SYNC_SECONDS = 90  # seconds of each source's recent audio kept for matching; providers run up to a minute apart
    SYNC_MIN = 12      # seconds of audio each side needs before a match is tried
    SYNC_EVERY = 180   # seconds before a matched backup's offset is checked again
    SYNC_RETRY = 4     # seconds between match attempts while a backup is unmatched

    def __init__(self, relay, sid, sources, heights=None, max_sources=2):
        self.relay, self.sid = relay, sid
        self.max_sources = max(2, int(max_sources))
        heights = list(heights) if heights is not None else [None] * len(sources)
        # Each source: page URL, headers, resolved media playlist URL, last playlist, health.
        self.sources = [{'url':url, 'headers':headers or {}, 'media':None, 'playlist':None,
                         'resolver':is_resolver_url(url, relay.resolver),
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
        self.output_end_pts = None  # continuous 33-bit output PTS end for seamless cross-encoder rebasing
        self.last_span = None  # seconds of video in the segment _rebase_segment last saw
        self.switch_reason = 'start'  # why the relay last changed source, for telemetry
        self.reported_short = set()  # sources whose overstated segments were reported
        self.rebase_offset = {}  # source index -> 33-bit PTS/DTS/PCR delta applied to segments from that source
        self.kept = list(range(len(sources)))  # which of the offered sources survived prepare, in order
        self.aligned = set()  # backups whose clock matched the primary's in the background comparison
        self.clocks = {}  # source index -> first timestamp of its newest segment, read once
        self.join_thread = None
        self.loader = concurrent.futures.ThreadPoolExecutor(max_workers=max(8, len(sources) * 3))
        self.hedge_pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(6, len(sources) * 2))
        self.returns = 0
        self.last_switch = time.monotonic()
        self.rewind = None
        self.sync = {}        # source index -> (source 0 pts - this source's pts) % 2**33, from matching audio
        self.sync_at = {}     # source index -> when its offset was last measured
        self.sync_audio = {}  # source index -> recent consecutive raw segments: {'last': seq, 'datas': [(duration, bytes)]}
        self.sync_thread = None

    def fetch(self, source, url, timeout, limit=MAX_SEGMENT, attempts=2, truncate=False):
        if url.startswith(self.relay.base + '/'):
            # Wrapped and tokenized sources already live in this relay.
            return self.relay.get(url[len(self.relay.base):])[0]
        if source['resolver'] and is_resolver_url(url, self.relay.resolver):
            return fetch_resolver(url, self.relay.resolver, source['headers'], timeout, limit, attempts=attempts)
        return _download(url, headers=source['headers'], timeout=timeout, limit=limit, attempts=attempts, truncate=truncate)

    def load(self, index, timeout=None, attempts=None):
        source = self.sources[index]
        first = source['playlist'] is None
        if timeout is None: timeout = 6 if first else max(3, min(8, source['playlist'].target))
        if attempts is None: attempts = 2
        for _ in range(2):
            url = source['media'] or source['url']
            text = self.fetch(source, url, timeout, limit=1_000_000, attempts=attempts).decode('utf8', 'replace')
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
        if playlist.endlist or not playlist.segments:
            raise merge.Unsupported('not a live playlist with segments')
        target = self.timeline.target
        if not first and target is not None and any(segment.duration > max(target + 2.0, target * 1.5) for segment in playlist.segments):
            raise merge.Unsupported('segment exceeds the relay target duration')
        if source['resolver']:
            for segment in playlist.segments:
                parts = urllib.parse.urlsplit(segment.url)
                if parts.path == '/api/hls' and is_resolver_url(segment.url, self.relay.resolver):
                    wrapped = urllib.parse.parse_qs(parts.query).get('url', [''])[0]
                    name = urllib.parse.urlsplit(wrapped).path.rsplit('/', 1)[-1]
                    if name: segment.name = name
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
        resolver = source['resolver'] and is_resolver_url(target, self.relay.resolver)
        try:
            if resolver: fetch_resolver(target, self.relay.resolver, source['headers'], timeout=10, limit=8 * 1024 * 1024)
            else: _download(target, referer, timeout=10, limit=8 * 1024 * 1024)
        except (OSError, ValueError, urllib.error.URLError):
            source[kind + '_source'], source[kind + '_url'] = None, None
            return None
        source[kind + '_source'] = target
        source[kind + '_url'] = self.relay.base + route + self.relay.keep(self.sid, target, referer, resolver=resolver)
        return source[kind + '_url']

    def healthy(self, index):
        if index not in self.kept: return False
        source = self.sources[index]; playlist = source['playlist']
        if playlist is None or source['failures'] >= 2: return False
        # Fail over before the player's buffer runs out; a healthy backup makes switching cheap.
        # A backup is judged as of its last reload: a slow download on the active source can hold up
        # reloads for longer than the window, and a backup must not look stalled for that.
        seen = time.monotonic() if index == self.active else source['checked']
        return seen - source['advanced'] < max(3, 1.5 * playlist.target + .5)

    def prepare(self):
        """Start on the chosen source; backups that miss PREPARE_WAIT join while it plays.

        The primary must work. A backup's playlist gets PREPARE_WAIT seconds from the start so a slow
        one cannot delay a ready primary; the rest keep loading in the background and are added to
        the session as they arrive."""
        started = time.monotonic()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(self.sources))
        try:
            loads = [pool.submit(self._try_load, index, self.PRIMARY_TIMEOUT, 1) if index == 0
                     else pool.submit(self._try_load, index, None, 1) for index in range(len(self.sources))]
            if not loads[0].result(): return 0
            concurrent.futures.wait(loads[1:], timeout=max(0, started + self.PREPARE_WAIT - time.monotonic()))
            usable = [0] + [index for index, load in enumerate(loads) if index and load.done() and load.result()]
            late = {index: load for index, load in enumerate(loads) if index and not load.done()}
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
        if len(usable) > 2:
            if self.max_sources <= 2:
                usable = [0, self.best_backup(usable)]
            elif len(usable) > self.max_sources:
                usable = [0] + self.rank_backups(usable)[:self.max_sources - 1]
        self.kept = usable
        playlists = [self.sources[index]['playlist'] for index in usable]
        self.timeline.target = math.ceil(max(max(playlist.target, max(segment.duration for segment in playlist.segments))
                                             for playlist in playlists))
        if late:
            self.join_thread = threading.Thread(target=self._join_late, args=(late,), daemon=True)
            self.join_thread.start()
        elif len(usable) > 2:
            self.join_thread = threading.Thread(target=self._rank_late, daemon=True)
            self.join_thread.start()
        return len(self.kept)

    def _compare_backups(self, usable, *, probe_all=False):
        main = self.sources[0]
        verdicts = {index: self.shares_timeline(main, self.sources[index]) for index in usable[1:]}
        settled = None if probe_all else next((index for index in usable[1:] if verdicts[index]), None)
        unknown = [index for index in usable[1:] if verdicts[index] is None and (settled is None or index < settled)]
        if unknown:
            pending = [index for index in [0] + unknown if index not in self.clocks]
            if pending:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(pending))
                try:
                    jobs = [pool.submit(self.clock, self.sources[index]) for index in pending]
                    concurrent.futures.wait(jobs, timeout=self.PROBE_WAIT)
                    for index, job in zip(pending, jobs):
                        if job.done(): self.clocks[index] = job.result()
                finally:
                    pool.shutdown(wait=False)
            clock = self.clocks.get(0)
            for index in unknown:
                other = self.clocks.get(index)
                verdicts[index] = None not in (clock, other) and abs(merge.pts_seconds(clock, other)) <= self.SAME_CLOCK
        return {index: bool(verdict) for index, verdict in verdicts.items()}

    def best_backup(self, usable):
        """Of several working backups, the first that lines up with the primary, else the first.

        Sources from different encoders share no clock or segment names, so switching to them replays
        or skips seconds; one that lines up resumes exactly where the primary stopped. Playlists settle
        most pairs for free; the rest need a segment each, downloaded together, the primary's once,
        so the caller preparing a session skips that probe to start playback immediately."""
        verdicts = self._compare_backups(usable, probe_all=False)
        return next((index for index in usable[1:] if verdicts[index]), usable[1])

    def rank_backups(self, usable):
        """Order working backups with aligned sources first, preserving priority within each tier."""
        verdicts = self._compare_backups(usable, probe_all=True)
        return [i for i in usable[1:] if verdicts[i]] + [i for i in usable[1:] if not verdicts[i]]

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
        url = source['playlist'].segments[-1].url
        direct = not source['resolver'] and not url.startswith(self.relay.base + '/')
        if direct:
            try:
                data = self.fetch(source, url, 8, limit=PROBE_BYTES, attempts=1, truncate=True)
            except (OSError, ValueError, urllib.error.URLError):
                return None
            try:
                pts = merge.first_pts(_media(data))
                if pts is not None: return pts
            except ValueError:
                pass
        try: return merge.first_pts(_media(self.fetch(source, url, 15)))
        except (OSError, ValueError, urllib.error.URLError): return None

    def _try_load(self, index, timeout=None, attempts=None):
        try: self.load(index, timeout=timeout, attempts=attempts); return True
        except (OSError, ValueError, UnicodeError, urllib.error.URLError): return False

    def _join_late(self, late):
        """Add backups whose playlist missed the start window, then prefer one that lines up."""
        remaining = {future: index for index, future in late.items()}
        while remaining and not self.stopped.is_set():
            done, _ = concurrent.futures.wait(list(remaining), timeout=.25, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                index = remaining.pop(future)
                try: ok = future.result()
                except Exception: ok = False
                if ok and not self.stopped.is_set():
                    self._attach_backup(index)
        if self.stopped.is_set(): return
        self._rank_late()

    def _attach_backup(self, index):
        source = self.sources[index]
        if source['playlist'] is None: return False
        primary_height = self.sources[0]['height']
        if primary_height and source['variants']:
            height, _, variant = merge.choose_variant(source['variants'], primary_height)
            if variant != source['media']:
                source['media'] = variant
                if height: source['height'] = height
                if not self._try_load(index): return False
        with self.lock:
            self.timeline.target = math.ceil(max(self.timeline.target or 0, source['playlist'].target,
                                               max((segment.duration for segment in source['playlist'].segments), default=0)))
            if index not in self.kept:
                self.kept.append(index)
        return True

    def _rank_late(self):
        backups = sorted(index for index in self.kept if index)
        if len(backups) < 2: return
        verdicts = self._compare_backups(self.kept, probe_all=self.max_sources > 2)
        order = [index for index in backups if verdicts[index]] + [index for index in backups if not verdicts[index]]
        self.aligned = {index for index in backups if verdicts[index]}
        used = {self.active, self.timeline.last_source, *self.timeline.cursor}
        keep = [0] + [index for index in order if index in used]
        for index in order:
            if len(keep) >= self.max_sources: break
            if index not in keep: keep.append(index)
        with self.lock:
            self.kept = keep

    def wait_backups(self, timeout=None):
        """Wait for background backup joins and ranking; return how many sources are usable."""
        thread = self.join_thread
        if thread is not None: thread.join(timeout)
        return len(self.kept)

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive(): return
            self.requested = time.monotonic(); self.error = None
            self.thread = threading.Thread(target=self.run, daemon=True); self.thread.start()
            if (self.sync_thread is None or not self.sync_thread.is_alive()) and len(self.kept) > 1 and audiosync.decoder():
                self.sync_thread = threading.Thread(target=self._sync_loop, daemon=True); self.sync_thread.start()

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

    def _ranked_candidates(self, now, *, skip_lagged=False):
        """Healthy non-active source indices ordered by alignment, health, download pace, and height."""
        kept = list(self.kept)
        if self.active not in kept: return []
        active_src = self.sources[self.active]
        start = kept.index(self.active)
        candidates = []
        for offset in range(1, len(kept)):
            idx = kept[(start + offset) % len(kept)]
            if not self.healthy(idx):
                continue
            lagging = self.lagged(idx, now)
            if skip_lagged and lagging:
                continue
            cand = self.sources[idx]
            aligned = idx in self.exact or idx in self.aligned or self.sync_shift(self.active, idx) is not None or (
                active_src['playlist'] is not None and cand['playlist'] is not None
                and self.shares_timeline(active_src, cand) is True
            )
            pace = cand['pace'][-1] if cand['pace'] else 0.5
            key = (lagging, not aligned, cand['failures'], pace, -(cand['height'] or 0), offset)
            candidates.append((key, idx))
        candidates.sort(key=lambda item: item[0])
        return [idx for _, idx in candidates]

    def switch(self, reason):
        now = time.monotonic()
        self.switch_reason = reason
        # A source left for being slow, stalling or failing a segment is not gone back to just for speed:
        # otherwise a flaky source and a slow one trade places every few seconds.
        self.sources[self.active]['lagging'] = now
        # A slow source still beats a stalled one, but leaving one slow source for another gains nothing.
        for candidate in self._ranked_candidates(now, skip_lagged=(reason == 'falling behind')):
            if self.active == 0: self.sources[0]['up'] = None
            self.active = candidate; self.switches += 1; self.last_switch = now; self.sources[candidate]['pace'] = []
            return True
        return False

    def backup_ready(self):
        return any(self.healthy(index) for index in list(self.kept) if index != self.active)

    def lagged(self, index, now):
        lagging = self.sources[index]['lagging']
        return lagging is not None and now - lagging < self.LAG_MEMORY

    @staticmethod
    def same_timeline(main, other):
        """True when the two sources are provably showing the same moments, not just similar ones."""
        if main['playlist'] is None or other['playlist'] is None: return False
        a, b = main['playlist'].segments, other['playlist'].segments
        return bool({s.name for s in a} & {s.name for s in b})

    def steer(self):
        """Leave a stalled source or one slower than real time; only return to the chosen source when both
        feeds share one timeline, after a long steady spell and at most once per session. Otherwise a
        flaky primary bounces playback between streams from different encoders at different times."""
        now = time.monotonic()
        chosen, source = self.sources[0], self.sources[self.active]
        chosen['up'] = (chosen['up'] or now) if self.healthy(0) else None
        if not self.healthy(self.active):
            self.switch('stalled')
        elif (len(source['pace']) == 2 and min(source['pace']) > .9) or (source['pace'] and source['pace'][-1] > 1.5):
            # Its playlist advances, so it looks healthy, but the player's buffer drains while it downloads.
            self.switch('falling behind')
        elif (self.active != 0 and chosen['up'] is not None and self.returns < self.MAX_RETURNS
              and now - chosen['up'] >= self.RETURN_AFTER and now - self.last_switch >= self.RETURN_AFTER
              and (self.active in self.exact or self.same_timeline(chosen, source)
                   or self.sync_shift(self.active, 0) is not None)):
            self.active = 0; self.switches += 1; self.returns += 1; self.last_switch = now
            chosen['pace'] = []; chosen['lagging'] = None
        return None

    def run(self):
        first = True
        while not self.stopped.is_set():
            if self.rewind is None and time.monotonic() - self.requested > self.IDLE: return
            started = time.monotonic()
            if first: first = False
            else: self.refresh()
            progressed = self.pump(self.steer())
            target = (self.sources[self.active]['playlist'] or merge.Playlist(4, [], False)).target
            if not progressed:
                pace = self.sources[self.active]['pace']
                wait_cap = min(1.5, target / 3) if pace and pace[-1] > .75 else min(3, target / 2)
                floor = .3 if pace and pace[-1] > .75 else .5
                self.stopped.wait(max(floor, wait_cap - (time.monotonic() - started)))

    def refresh(self):
        """Reload every playlist at once, waiting only for the active one; a hung backup must not hold up playback."""
        for index in list(self.kept):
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
        for index in list(self.kept):
            source = self.sources[index]
            if index == self.active or not source['playlist']: continue
            for other in source['playlist'].segments:
                if other.name == segment.name: yield source, other.url

    def align(self, source, segments, plan):
        """Use transport-stream timestamps to resume exactly when both sources share a clock."""
        first = plan[0][0]
        try: data = _media(self.fetch(source, first.url, max(4, min(15, first.duration * 1.5))))
        except (OSError, ValueError, urllib.error.URLError): return plan, {}
        measured, expected = merge.first_pts(data), self.timeline.end_pts
        source_index = self.sources.index(source)
        target = expected
        if measured is None:
            return plan, {first.url: data}
        shift = self.sync_shift(self.timeline.last_source, source_index)
        if abs(merge.pts_seconds(expected, measured)) <= self.SAME_CLOCK:
            self.exact.add(source_index)
        elif shift is not None:
            # Different encoders, but their audio says which moment of this source the last one stopped at.
            return self._cut_at(source, segments, first, data, measured, (expected + shift) % merge.PTS_MOD)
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
            return _media(self.fetch(owner, url, timeout, attempts=attempts))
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
        for index in self._ranked_candidates(time.monotonic()):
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

    def _cancel_remaining(self, batch, index, pending):
        for rem_seg, _ in batch[index + 1:]:
            r_fut = pending.pop(rem_seg.url, None)
            if r_fut is not None:
                r_fut.cancel()

    def _wait_or_speculate(self, fut, segment, timeout, batch, index, pending):
        """Wait for a segment fetch; if it stalls past the cross-encoder threshold, race a healthy backup."""
        if not fut.done() and not list(self.alternates(segment)) and self.backup_ready():
            hedge = max(self.HEDGE_MIN, min(self.HEDGE_MAX * 2.0, segment.duration * self.CROSS_HEDGE_SCALE))
            done, _ = concurrent.futures.wait([fut], timeout=hedge)
            if fut not in done:
                spec_fut = self.hedge_pool.submit(self._speculative_backup)
                done, _ = concurrent.futures.wait(
                    [fut, spec_fut], timeout=timeout,
                    return_when=concurrent.futures.FIRST_COMPLETED)
                if spec_fut in done and spec_fut.result() is not None and (not fut.done() or fut.result()[1] is None):
                    backup_idx, b_seg, b_disc, b_data = spec_fut.result()
                    fut.cancel()
                    self._cancel_remaining(batch, index, pending)
                    if self.active == 0: self.sources[0]['up'] = None
                    self.active = backup_idx; self.switches += 1; self.sources[backup_idx]['pace'] = []
                    self._commit_segment(backup_idx, self.sources[backup_idx], b_seg, b_disc, b_data)
                    return True, None
                spec_fut.cancel()
        return False, fut.result()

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
                switched, result = self._wait_or_speculate(pending.pop(segment.url), segment, timeout, batch, index, pending)
                if switched: return True
                owner, data, elapsed = result
                used_candidates = True
            else:
                if not list(self.alternates(segment)) and self.backup_ready():
                    fut = self.loader.submit(self._fetch_segment, source, segment, timeout)
                    switched, result = self._wait_or_speculate(fut, segment, timeout, batch, index, pending)
                    if switched: return True
                    owner, data, elapsed = result
                else:
                    owner, data, elapsed = self._fetch_segment(source, segment, timeout)
                used_candidates = True
            if used_candidates and owner is source and data is not None:
                source['pace'] = (source['pace'] + [elapsed / max(.1, segment.duration)])[-2:]
            if data is None:
                self._cancel_remaining(batch, index, pending)
                source['failures'] += 1
                if self.switch('segment failed'): return True
                attempts = self.failed.get(segment.url, 0) + 1
                self.failed = {segment.url: attempts}
                if attempts >= 2:
                    # Nowhere else to get it: drop one segment rather than freeze live playback.
                    with self.lock: self.timeline.skip(self.active, segment)
                    telemetry.event('relay_skip', sid=self.sid[:6], source=self.active, host=telemetry.scrub_url(segment.url))
                    return True
                return False
            if owner is not source:
                owner_idx = self.sources.index(owner)
                owner_seg = next((s for s in (owner['playlist'].segments if owner['playlist'] else ())
                                  if s.name == segment.name), segment)
                self._commit_segment(owner_idx, owner, owner_seg, discontinuity, data)
                self._cancel_remaining(batch, index, pending)
                # The active source's playlist still advances but its segments fail; follow the mirror that served this one.
                if self.active == 0: self.sources[0]['up'] = None
                self.active = owner_idx; self.switches += 1; owner['pace'] = []
                return True
            self._commit_segment(self.active, source, segment, discontinuity, data)
        return bool(plan)

    def _cut_at(self, source, segments, first, data, measured, target):
        """Plan that resumes at timestamp target of this source: the segment holding it, cut at a keyframe."""
        position = segments.index(first)
        starts, offset = {}, 0.0
        for index in range(position, len(segments)):
            starts[index] = offset; offset += segments[index].duration
        offset = 0.0
        for index in range(position - 1, -1, -1):
            offset -= segments[index].duration; starts[index] = offset
        behind = merge.pts_seconds(target, measured)
        holding = next((i for i in range(len(segments)) if behind < starts[i] + segments[i].duration), None)
        if holding is None: return [], {}  # that moment is not published here yet: wait rather than replay
        prefetched = {}
        if behind > starts[holding]:
            try:
                raw = data if holding == position else _media(self.fetch(
                    source, segments[holding].url, max(4, min(15, segments[holding].duration * 1.5))))
            except (OSError, ValueError, urllib.error.URLError):
                raw = None
            # The keyframe nearest the moment, before or after it, or the next segment's start if nearer:
            # a cut can only start on a keyframe, so this halves the worst jump.
            end = starts[holding] + segments[holding].duration
            options = [(abs(merge.pts_seconds(k, target)), k) for k in (merge.keyframe_pts(raw) if raw else [])]
            if holding + 1 < len(segments): options.append((end - behind, None))
            choice = min(options, key=lambda option: option[0])[1] if options else None
            cut = merge.trim_to_keyframe(raw, choice) if raw is not None and choice is not None else None
            start_pts = merge.first_pts(cut) if cut else None
            if cut and start_pts is not None:
                segment = segments[holding]
                trimmed = merge.Segment(segment.seq, segment.url,
                                        max(.1, segment.duration - max(0.0, merge.pts_seconds(start_pts, measured) - starts[holding])),
                                        segment.pdt, segment.discontinuity)
                prefetched[segment.url] = cut
                return ([(trimmed, True)] + [(s, s.discontinuity) for s in segments[holding + 1:]]), prefetched
            holding += 1
            if holding >= len(segments): return [], {}
        elif holding == position:
            prefetched[first.url] = data
        return [(s, i == 0 or s.discontinuity) for i, s in enumerate(segments[holding:])], prefetched

    def sync_shift(self, a, b):
        """Add this to a timestamp of source a to get the same moment's timestamp in source b, or None."""
        if a is None or a == b: return None
        known = {0: 0, **self.sync}
        if a not in known or b not in known: return None
        return (known[a] - known[b]) % merge.PTS_MOD

    def _sync_keep(self, index, segment, data, discontinuity=False):
        """Remember a raw segment of a source for matching audio, keeping only a consecutive recent run."""
        if len(data) < 188 or data[0] != 0x47: return
        ring = self.sync_audio.get(index)
        if ring is None or discontinuity or segment.seq != ring['last'] + 1:
            ring = self.sync_audio[index] = {'last': segment.seq, 'datas': []}
        ring['datas'].append((segment.duration, data)); ring['last'] = segment.seq
        while len(ring['datas']) > 1 and sum(d for d, _ in ring['datas'][1:]) >= self.SYNC_SECONDS:
            ring['datas'].pop(0)

    def _sync_seconds(self, index):
        ring = self.sync_audio.get(index)
        return sum(d for d, _ in ring['datas']) if ring else 0.0

    def _syncable(self, index):
        source = self.sources[index]
        playlist = source['playlist']
        return playlist is not None and not playlist.key and not playlist.init and not source['key_url'] and not source['init_url']

    def _sync_collect(self, index):
        """Download a source's segments published since the last collected one; stop at the first failure
        so the next round retries it rather than leaving a hole."""
        source, ring = self.sources[index], self.sync_audio.get(index)
        segments = source['playlist'].segments if source['playlist'] else []
        if ring is not None and segments and segments[-1].seq < ring['last']: ring = None  # numbering restarted
        new = [s for s in segments if ring is None or s.seq > ring['last']]
        budget = 0.0
        for position in range(len(new) - 1, -1, -1):  # only as much as can matter
            budget += new[position].duration
            if budget > self.SYNC_SECONDS: new = new[position + 1:]; break
        for segment in new:
            if self.stopped.is_set(): return
            try: data = _media(self.fetch(source, segment.url, max(4, min(15, segment.duration * 1.5)), attempts=1))
            except (OSError, ValueError, urllib.error.URLError): return
            with self.lock: self._sync_keep(index, segment, merge.audio_only(data), segment.discontinuity)

    def measure_sync(self, a, b):
        """Match the audio of sources a and b and record b's (or a's) offset to source 0; True on a match."""
        chunks = []
        for index in (a, b):
            ring = self.sync_audio.get(index)
            if not ring or self._sync_seconds(index) < self.SYNC_MIN: return False
            with self.lock: datas = [d for _, d in ring['datas']]
            chunks.append(audiosync.chunk(datas))
        if None in chunks: return False
        found = audiosync.clock_offset(*chunks)
        if found is None: return False
        delta = found[0]  # pts_a - pts_b
        known = {0: 0, **self.sync}
        if a in known: self.sync[b] = (known[a] + delta) % merge.PTS_MOD; measured = b
        elif b in known: self.sync[a] = (known[b] - delta) % merge.PTS_MOD; measured = a
        else: return False
        self.sync.pop(0, None)
        self.sync_at[measured] = time.monotonic()
        return True

    def _sync_due(self, index, now):
        return index != 0 and (index not in self.sync or now - self.sync_at.get(index, 0) >= self.SYNC_EVERY)

    def _sync_loop(self):
        """Keep every source's offset to the chosen one known, so any switch lands on the same moment.

        It keeps its own recent segments of each source, apart from playback, so switching does not
        reset them. Sources sharing names or a clock with the chosen one need no audio."""
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(2, len(self.sources)))
        attempted = 0.0
        self.stopped.wait(3)  # playback's first segments come first
        try:
            while not self.stopped.is_set() and self.thread is not None and self.thread.is_alive():
                now = time.monotonic()
                kept = [i for i in list(self.kept) if self._syncable(i)]
                # Shared segment names prove one timeline. Program dates do not: each provider stamps its own
                # wall clock, and two restreams can agree within seconds yet show moments far apart.
                due = [i for i in kept if self._sync_due(i, now) and i not in self.exact
                       and not self.same_timeline(self.sources[0], self.sources[i])]
                if due and len(kept) > 1:
                    jobs = [pool.submit(self._sync_collect, i) for i in kept]
                    concurrent.futures.wait(jobs, timeout=30)
                    if now - attempted >= self.SYNC_RETRY:
                        attempted = now
                        for index in due:
                            # Against the chosen source when it is playable, else any source already matched.
                            anchors = [0] + [i for i in kept if i in self.sync and i != index]
                            for anchor in anchors:
                                if anchor not in kept or self._sync_seconds(anchor) < self.SYNC_MIN: continue
                                try:
                                    if self.measure_sync(anchor, index): break
                                except Exception:  # noqa: BLE001 - matching must never reach playback
                                    break
                else:
                    with self.lock: self.sync_audio.clear()  # nothing to match until the next check
                self.stopped.wait(2)
        finally:
            pool.shutdown(wait=False)

    def _rebase_segment(self, source_index, source, segment, data):
        """Shift MPEG-TS PTS/DTS/PCR so cross-encoder switches keep a monotonic output timeline."""
        if source['key_url'] or source['init_url'] or len(data) < 188 or data[0] != 0x47:
            return data
        video = merge.video_bounds(data)
        self.last_span = None
        if video:
            min_ts, max_ts, frames = video
            frame = round((max_ts - min_ts) % merge.PTS_MOD / (frames - 1)) if frames > 1 else 3003
            if frames > 1: self.last_span = ((max_ts - min_ts) % merge.PTS_MOD + frame) / 90000
        else:
            (min_ts, max_ts), frame = merge.ts_timestamp_bounds(data), 3003
        if min_ts is None:
            return data
        if self.output_end_pts is None:
            delta = 0
        elif source_index == self.timeline.last_source and source_index in self.rebase_offset:
            delta = self.rebase_offset[source_index]
            gap = merge.pts_seconds((min_ts + delta) % merge.PTS_MOD, self.output_end_pts)
            if gap < -0.5 or gap > 2.5:
                delta = (self.output_end_pts - min_ts) % merge.PTS_MOD
                telemetry.event('relay_rebase', sid=self.sid[:6], source=source_index, gap=gap,
                                host=telemetry.scrub_url(segment.url))
        elif abs(merge.pts_seconds(min_ts, self.output_end_pts)) <= 1.0:
            delta = 0
        else:
            delta = (self.output_end_pts - min_ts) % merge.PTS_MOD
        self.rebase_offset[source_index] = delta
        if delta:
            data = merge.rebase_ts(data, delta)
        out_min = (min_ts + delta) % merge.PTS_MOD
        out_max = (max_ts + delta) % merge.PTS_MOD
        if out_max == out_min:
            self.output_end_pts = (out_min + round(segment.duration * 90000)) % merge.PTS_MOD
        else:
            self.output_end_pts = (out_max + frame) % merge.PTS_MOD
        return data

    def _commit_segment(self, source_index, source, segment, discontinuity, data):
        key = f'{self.timeline.next_seq}'
        raw_pts = merge.first_pts(data)
        with self.lock:
            if not source['key_url'] and not source['init_url'] and len(data) >= 188 and data[0] == 0x47:
                if discontinuity or self.timeline.gap or self.output_end_pts is None:
                    data = merge.trim_to_keyframe(data)
                data = self._rebase_segment(source_index, source, segment, data)
                span = self.last_span
                if span and span < segment.duration * self.SHORT_SEGMENT and source_index not in self.reported_short:
                    self.reported_short.add(source_index)
                    telemetry.event('relay_short_segments', sid=self.sid[:6], source=source_index,
                                    listed=segment.duration, video=span, host=telemetry.scrub_url(segment.url))
                if span and span < segment.duration * self.SHORT_SEGMENT:
                    # The playlist overstates this segment (one source labels 2 s of video 9.28 s); list what it holds.
                    segment = merge.Segment(segment.seq, segment.url, round(span, 3), segment.pdt, segment.discontinuity)
            if self.timeline.last_source is not None and source_index != self.timeline.last_source:
                telemetry.event('relay_switch', sid=self.sid[:6], to=source_index, frm=self.timeline.last_source,
                                reason=self.switch_reason, host=telemetry.scrub_url(segment.url))
            self.timeline.commit(source_index, segment, discontinuity, key, raw_pts,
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
    def __init__(self, *, resolver=None):
        self.resolver = resolver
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
        ports = tuple(map(int, os.environ.get('SPORTS_CLI_RELAY_PORTS', '0').split(',')))
        for port in ports:
            try:
                self.http = _Server(('127.0.0.1', port), Handler)
                break
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE or port == ports[-1]:
                    raise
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

    def keep(self, sid, target, referer, *, resolver=False):
        """Remember a remote resource under a session-scoped key and return that key."""
        key = hashlib.sha256((sid+target).encode()).hexdigest()[:32]
        with self.lock:
            if len(self.resources) > 4000: self.resources.clear()
            self.resources[key] = (target, referer, resolver)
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

    def add_merged(self, sources, minimum=2, heights=None, max_sources=2):
        """Serve live sources as one prefetched playlist; return (url, usable sources) or (None, usable)."""
        sid = secrets.token_urlsafe(18)
        session = Merged(self, sid, sources, heights=heights, max_sources=max_sources)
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
            url, referer, _ = resource
            return unwrap_segment(_download(url, referer)), 'video/mp2t'
        if path.startswith('/raw/') and path.endswith('.ts'):
            resource = self.resources.get(path[len('/raw/'):-3])
            if not resource: raise ValueError('unknown segment')
            url, referer, _ = resource
            return _download(url, referer), 'video/mp2t'
        if path.startswith(('/resource/', '/init/')):
            init = path.startswith('/init/')
            resource = self.resources.get(path.split('/', 2)[2])
            if not resource: raise ValueError('unknown resource')
            url, referer, resolver = resource
            headers = {'Referer': referer} if referer else {}
            data = fetch_resolver(url, self.resolver, headers) if resolver else _download(url, referer)
            return data, 'video/mp4' if init else 'application/octet-stream'
        raise ValueError('unknown path')

    def close(self):
        for session in list(self.merged.values()): session.stop()
        self.http.shutdown(); self.http.server_close()
