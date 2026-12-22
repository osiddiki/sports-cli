"""Live HLS merging: one verified output timeline built from equivalent sources.

The relay downloads each segment before listing it, so the player never sees a
segment that failed. When the active source stalls or fails, the timeline
continues from another source at the closest matching point.
"""
from __future__ import annotations
import datetime
import math
import time
import urllib.parse


class Unsupported(ValueError):
    """The playlist uses a feature the merger does not splice safely."""


class Segment:
    __slots__ = ('seq', 'url', 'duration', 'pdt', 'discontinuity', 'name')

    def __init__(self, seq, url, duration, pdt=None, discontinuity=False):
        self.seq, self.url, self.duration = seq, url, duration
        self.pdt, self.discontinuity = pdt, discontinuity
        self.name = urllib.parse.urlsplit(url).path.rsplit('/', 1)[-1]


class Playlist:
    __slots__ = ('target', 'segments', 'endlist', 'key', 'init')

    def __init__(self, target, segments, endlist, key=None, init=None):
        self.target, self.segments, self.endlist = target, segments, endlist
        self.key, self.init = key, init


def _attributes(text):
    out, key, value, quoted, reading_key = {}, '', '', False, True
    for ch in text + ',':
        if reading_key:
            if ch == '=': reading_key = False
            elif ch != ',': key += ch
        elif ch == '"': quoted = not quoted
        elif ch == ',' and not quoted:
            out[key.strip().upper()] = value; key, value, reading_key = '', '', True
        else: value += ch
    return out


def _timestamp(text):
    try:
        return datetime.datetime.fromisoformat(text.strip().replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _height(attrs):
    resolution = attrs.get('RESOLUTION', '')
    if 'x' in resolution.lower():
        try: return int(resolution.lower().split('x', 1)[1])
        except ValueError: return 0
    return 0


def parse_variants(text, base):
    """Return [(height, bandwidth, url), ...] for a master playlist, or None for media playlists."""
    if '#EXT-X-STREAM-INF' not in text: return None
    variants, info = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('#EXT-X-MEDIA:'):
            attrs = _attributes(line[len('#EXT-X-MEDIA:'):])
            if attrs.get('TYPE') == 'AUDIO' and attrs.get('URI'):
                raise Unsupported('separate audio renditions')
        elif line.startswith('#EXT-X-STREAM-INF:'):
            attrs = _attributes(line[len('#EXT-X-STREAM-INF:'):])
            try: bandwidth = int(attrs.get('BANDWIDTH') or 0)
            except ValueError: bandwidth = 0
            info = (_height(attrs), bandwidth)
        elif line and not line.startswith('#') and info is not None:
            variants.append((info[0], info[1], urllib.parse.urljoin(base, line)))
            info = None
    if not variants: raise Unsupported('master playlist has no variants')
    return variants


def choose_variant(variants, target_height=None):
    """Pick the variant matching target_height when known, else the highest bandwidth."""
    if target_height:
        sized = [v for v in variants if v[0] > 0]
        if sized:
            return min(sized, key=lambda v: (abs(v[0] - target_height), v[0] < target_height, -v[1]))
    return max(variants, key=lambda v: (v[1], v[0]))


def variant_url(text, base, target_height=None):
    """Return the chosen variant URL of a master playlist, or None for media playlists."""
    variants = parse_variants(text, base)
    return choose_variant(variants, target_height)[2] if variants else None


def parse_media(text, base):
    if not text.lstrip().startswith('#EXTM3U'): raise ValueError('invalid playlist')
    sequence, target, segments, endlist = 0, 6.0, [], False
    duration, next_pdt, discontinuity = None, None, False
    key, init = None, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line: continue
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            sequence = int(line.split(':', 1)[1])
        elif line.startswith('#EXT-X-TARGETDURATION:'):
            target = float(line.split(':', 1)[1])
        elif line.startswith('#EXTINF:'):
            duration = float(line[len('#EXTINF:'):].split(',', 1)[0])
        elif line.startswith('#EXT-X-PROGRAM-DATE-TIME:'):
            next_pdt = _timestamp(line.split(':', 1)[1])
        elif line == '#EXT-X-DISCONTINUITY':
            discontinuity = True
        elif line == '#EXT-X-ENDLIST':
            endlist = True
        elif line.startswith('#EXT-X-KEY:'):
            attributes = _attributes(line[len('#EXT-X-KEY:'):])
            method = attributes.get('METHOD', 'NONE')
            if method == 'AES-128': key = attributes
            elif method != 'NONE': raise Unsupported('encrypted playlist')
        elif line.startswith('#EXT-X-MAP'):
            uri = _attributes(line[len('#EXT-X-MAP:'):]).get('URI')
            init = urllib.parse.urljoin(base, uri) if uri else None
        elif line.startswith(('#EXT-X-BYTERANGE', '#EXT-X-STREAM-INF')):
            raise Unsupported(line.split(':', 1)[0][1:].lower())
        elif not line.startswith('#'):
            length = duration if duration and duration > 0 else target
            segments.append(Segment(sequence + len(segments), urllib.parse.urljoin(base, line),
                                    length, next_pdt, discontinuity))
            next_pdt = next_pdt + length if next_pdt is not None else None
            duration, discontinuity = None, False
    return Playlist(target, segments, endlist, key, init)


PTS_MOD = 1 << 33


def _decode_pes_ts(buf, offset):
    return (((buf[offset] >> 1) & 7) << 30 | buf[offset + 1] << 22
            | (buf[offset + 2] >> 1) << 15 | buf[offset + 3] << 7 | buf[offset + 4] >> 1)


def _encode_pes_ts(value, prefix):
    return bytes([
        (prefix << 4) | (((value >> 30) & 7) << 1) | 1,
        (value >> 22) & 0xff,
        (((value >> 15) & 0x7f) << 1) | 1,
        (value >> 7) & 0xff,
        ((value & 0x7f) << 1) | 1,
    ])


def first_pts(data):
    """First presentation timestamp (90 kHz) in a transport stream, preferring video."""
    audio = None
    for pos in range(0, min(len(data), 188 * 4000) - 187, 188):
        if data[pos] != 0x47 or not data[pos + 1] & 0x40: continue
        start = pos + 4
        if data[pos + 3] & 0x20: start += 1 + data[pos + 4]
        pes = data[start:pos + 188]
        if len(pes) < 14 or pes[:3] != b'\x00\x00\x01' or not pes[7] & 0x80: continue
        pts = _decode_pes_ts(pes, 9)
        if 0xE0 <= pes[3] <= 0xEF: return pts
        if audio is None and 0xC0 <= pes[3] <= 0xDF: audio = pts
    return audio


def first_audio_pts(data):
    """First audio presentation timestamp (90 kHz) in a transport stream, or None."""
    for pos in range(0, min(len(data), 188 * 4000) - 187, 188):
        if data[pos] != 0x47 or not data[pos + 1] & 0x40: continue
        start = pos + 4
        if data[pos + 3] & 0x20: start += 1 + data[pos + 4]
        pes = data[start:pos + 188]
        if len(pes) < 14 or pes[:3] != b'\x00\x00\x01' or not pes[7] & 0x80: continue
        if 0xC0 <= pes[3] <= 0xDF: return _decode_pes_ts(pes, 9)  # not 0xBD: often timed ID3 metadata
    return None


def pts_seconds(later, earlier):
    """Signed difference between two 33-bit timestamps, in seconds."""
    difference = (later - earlier) % PTS_MOD
    if difference >= 1 << 32: difference -= PTS_MOD
    return difference / 90000


def ts_timestamp_bounds(data):
    """Return (min_ts, max_ts) across PES PTS/DTS in an MPEG-TS segment, or (None, None)."""
    n = len(data)
    if n < 188 or data[0] != 0x47:
        return None, None
    min_ts = max_ts = None
    pos = 0
    while pos + 188 <= n:
        if data[pos] != 0x47:
            pos += 1
            continue
        if data[pos + 1] & 0x40:
            afc = (data[pos + 3] >> 4) & 3
            if afc & 1:
                start = pos + 4 + ((1 + data[pos + 4]) if (afc & 2) else 0)
                if start + 14 <= pos + 188 and data[start:start + 3] == b'\x00\x00\x01':
                    flags = data[start + 7]
                    if flags & 0x80:
                        timestamps = [_decode_pes_ts(data, start + 9)]
                        if (flags & 0xC0) == 0xC0 and start + 19 <= pos + 188:
                            timestamps.append(_decode_pes_ts(data, start + 14))
                        for ts in timestamps:
                            if min_ts is None or pts_seconds(min_ts, ts) > 0:
                                min_ts = ts
                            if max_ts is None or pts_seconds(ts, max_ts) > 0:
                                max_ts = ts
        pos += 188
    return min_ts, max_ts


def align_packets(data):
    """The transport stream with any bytes between its 188-byte packets removed.

    A segment joined from parts can carry stray bytes at a join. Players skip them, but everything here
    steps packet by packet, and used to lose the rest of the segment there."""
    whole = len(data) - len(data) % 188
    if data[:whole:188].count(0x47) == whole // 188: return data[:whole] if whole < len(data) else data
    out, pos, n, synced = bytearray(), 0, len(data), True
    while pos + 188 <= n:
        # Once lost, two sync bytes a packet apart mark the next packet: 0x47 alone also occurs in video.
        if data[pos] == 0x47 and (synced or pos + 188 == n or (pos + 188 < n and data[pos + 188] == 0x47)):
            out += data[pos:pos + 188]; pos += 188; synced = True
            continue
        synced = False
        pos = data.find(b'\x47', pos + 1)
        if pos < 0: break
    return bytes(out)


def video_bounds(data):
    """(first, last, frames) of the video PES timestamps in an MPEG-TS segment, or None without video.

    Continuity is measured on one stream: a source can mux its audio seconds away from its video, so
    bounds taken across both would see an overlap or a gap that neither stream has."""
    first = last = None
    frames = 0
    for _, _, sid, pts, _ in _pes_starts(data):
        if not 0xE0 <= sid <= 0xEF or pts is None: continue
        frames += 1
        if first is None or pts_seconds(first, pts) > 0: first = pts
        if last is None or pts_seconds(pts, last) > 0: last = pts
    return (first, last, frames) if first is not None else None


def rebase_ts(data, delta):
    """Shift every PES PTS/DTS and adaptation-field PCR in an MPEG-TS segment by delta (mod 2^33)."""
    delta %= PTS_MOD
    n = len(data)
    if delta == 0 or n < 188 or data[0] != 0x47:
        return data
    buf = bytearray(data)
    pos = 0
    while pos + 188 <= n:
        if buf[pos] != 0x47:
            pos += 1
            continue
        afc = (buf[pos + 3] >> 4) & 3
        if afc & 2:
            af_len = buf[pos + 4]
            if af_len >= 7 and pos + 12 <= pos + 188 and (buf[pos + 5] & 0x10):
                b0, b1, b2, b3, b4 = buf[pos + 6:pos + 11]
                pcr = (((b0 << 25) | (b1 << 17) | (b2 << 9) | (b3 << 1) | (b4 >> 7)) + delta) % PTS_MOD
                buf[pos + 6] = (pcr >> 25) & 0xff
                buf[pos + 7] = (pcr >> 17) & 0xff
                buf[pos + 8] = (pcr >> 9) & 0xff
                buf[pos + 9] = (pcr >> 1) & 0xff
                buf[pos + 10] = ((pcr & 1) << 7) | (b4 & 0x7f)
        if (buf[pos + 1] & 0x40) and (afc & 1):
            start = pos + 4 + ((1 + buf[pos + 4]) if (afc & 2) else 0)
            if start + 14 <= pos + 188 and buf[start:start + 3] == b'\x00\x00\x01':
                flags = buf[start + 7]
                if flags & 0x80:
                    pts = (_decode_pes_ts(buf, start + 9) + delta) % PTS_MOD
                    buf[start + 9:start + 14] = _encode_pes_ts(pts, (buf[start + 9] >> 4) & 0x0f)
                    if (flags & 0xC0) == 0xC0 and start + 19 <= pos + 188:
                        dts = (_decode_pes_ts(buf, start + 14) + delta) % PTS_MOD
                        buf[start + 14:start + 19] = _encode_pes_ts(dts, (buf[start + 14] >> 4) & 0x0f)
        pos += 188
    return bytes(buf)


def trim_to_keyframe(data, not_before=None):
    """Trim leading non-IDR video and earlier audio from an MPEG-TS segment, keeping PAT/PMT/SDT.

    With not_before (a 90 kHz timestamp), start at the first keyframe from a quarter second before it
    on, and return None when the segment has no such keyframe.
    """
    n = len(data)
    if n < 188 or data[0] != 0x47:
        return data if not_before is None else None
    psi_pids = {0x0000, 0x0011}
    video_pid = None
    first_video_pos = None
    keyframe_pos = None
    keyframe_pts = None
    au_pos = None
    au_pts = None
    au_buf = bytearray()
    pos = 0
    while pos + 188 <= n:
        if data[pos] != 0x47:
            pos += 1
            continue
        pid = ((data[pos + 1] & 0x1f) << 8) | data[pos + 2]
        pusi = bool(data[pos + 1] & 0x40)
        afc = (data[pos + 3] >> 4) & 3
        if afc & 1:
            start = pos + 4 + ((1 + data[pos + 4]) if (afc & 2) else 0)
            if pid == 0x0000 and pusi and start < pos + 188:
                sec = start + 1 + data[start]
                if sec + 8 <= pos + 188 and data[sec] == 0x00:
                    sec_len = ((data[sec + 1] & 0x0f) << 8) | data[sec + 2]
                    end = min(pos + 188, sec + 3 + sec_len - 4)
                    for p in range(sec + 8, end - 3, 4):
                        prog = (data[p] << 8) | data[p + 1]
                        if prog != 0:
                            psi_pids.add(((data[p + 2] & 0x1f) << 8) | data[p + 3])
            elif pusi and start + 14 <= pos + 188 and data[start:start + 3] == b'\x00\x00\x01':
                sid = data[start + 3]
                if 0xE0 <= sid <= 0xEF:
                    if video_pid is None:
                        video_pid = pid
                    if pid == video_pid:
                        if first_video_pos is None:
                            first_video_pos = pos
                        au_pos = pos
                        au_pts = _decode_pes_ts(data, start + 9) if (data[start + 7] & 0x80) else None
                        au_buf = bytearray()
                        hdr = start + 9 + data[start + 8]
                        if hdr < pos + 188:
                            au_buf.extend(data[hdr:pos + 188])
            elif video_pid is not None and pid == video_pid and au_pos is not None and len(au_buf) < 4096:
                if start < pos + 188:
                    au_buf.extend(data[start:pos + 188])
            if au_pos is not None and au_buf:
                idx = 0
                while True:
                    found = au_buf.find(b'\x00\x00\x01', idx)
                    if found < 0 or found + 3 >= len(au_buf):
                        break
                    if (au_buf[found + 3] & 0x1f) in (5, 7):
                        if (not_before is None or au_pts is None
                                or pts_seconds(au_pts, not_before) >= -.25):
                            keyframe_pos = au_pos
                            keyframe_pts = au_pts
                        else:
                            # A keyframe before the cut point: skip the rest of this access unit.
                            au_pos, au_buf = None, bytearray()
                        break
                    idx = found + 3
                if keyframe_pos is not None:
                    break
        pos += 188
    if keyframe_pos is None:
        return data if not_before is None else None
    if keyframe_pos == first_video_pos:
        return data
    out = bytearray()
    keep_audio = False
    pos = 0
    while pos + 188 <= keyframe_pos:
        if data[pos] != 0x47:
            pos += 1
            continue
        pid = ((data[pos + 1] & 0x1f) << 8) | data[pos + 2]
        if pid in psi_pids:
            out.extend(data[pos:pos + 188])
        elif pid != video_pid:
            pusi = bool(data[pos + 1] & 0x40)
            afc = (data[pos + 3] >> 4) & 3
            if pusi and (afc & 1):
                start = pos + 4 + ((1 + data[pos + 4]) if (afc & 2) else 0)
                if start + 14 <= pos + 188 and data[start:start + 3] == b'\x00\x00\x01' and (data[start + 7] & 0x80):
                    if keyframe_pts is not None:
                        audio_pts = _decode_pes_ts(data, start + 9)
                        keep_audio = pts_seconds(keyframe_pts, audio_pts) <= 0.02
                    else:
                        keep_audio = False
            if keep_audio:
                out.extend(data[pos:pos + 188])
        pos += 188
    tail_end = keyframe_pos + ((n - keyframe_pos) // 188) * 188
    out.extend(data[keyframe_pos:tail_end])
    return bytes(out) if out else data


def _pes_starts(data):
    """(position, pid, stream id, pts or None, payload of the first packet) for each PES start in a transport stream."""
    for pos in range(0, len(data) - 187, 188):
        if data[pos] != 0x47 or not data[pos + 1] & 0x40: continue
        afc = (data[pos + 3] >> 4) & 3
        if not afc & 1: continue
        start = pos + 4 + ((1 + data[pos + 4]) if afc & 2 else 0)
        if start + 14 > pos + 188 or data[start:start + 3] != b'\x00\x00\x01': continue
        pid = ((data[pos + 1] & 0x1f) << 8) | data[pos + 2]
        pts = _decode_pes_ts(data, start + 9) if data[start + 7] & 0x80 else None
        yield pos, pid, data[start + 3], pts, data[start + 9 + data[start + 8]:pos + 188]


def keyframe_pts(data):
    """Timestamps of the video keyframes (IDR or SPS) that start an access unit in a transport stream."""
    found = []
    for _, _, sid, pts, payload in _pes_starts(data):
        if not 0xE0 <= sid <= 0xEF or pts is None: continue
        index = payload.find(b'\x00\x00\x01')
        while 0 <= index < len(payload) - 3:
            if payload[index + 3] & 0x1f in (5, 7): found.append(pts); break
            index = payload.find(b'\x00\x00\x01', index + 3)
    return found


def audio_only(data):
    """A transport stream without its video packets: what matching sound needs, at a few percent of the size."""
    video = {pid for _, pid, sid, _, _ in _pes_starts(data) if 0xE0 <= sid <= 0xEF}
    if not video: return data
    return b''.join(data[pos:pos + 188] for pos in range(0, len(data) - 187, 188)
                    if data[pos] == 0x47 and (((data[pos + 1] & 0x1f) << 8) | data[pos + 2]) not in video)


def realign(segments, position, measured, expected, tolerance=.5):
    """Index of the first segment that does not repeat already-played media.

    Returns len(segments) when the matching segment is not published yet; the
    caller then waits rather than replaying earlier media.
    """
    starts, offset = {}, 0.0
    for index in range(position, len(segments)):
        starts[index] = offset; offset += segments[index].duration
    offset = 0.0
    for index in range(position - 1, -1, -1):
        offset -= segments[index].duration; starts[index] = offset
    behind = pts_seconds(expected, measured)
    for index in range(len(segments)):
        if starts[index] >= behind - tolerance: return index
    return len(segments)


class Timeline:
    """Output segments the relay has already downloaded, across source switches."""

    def __init__(self, window=8, keep=24, start=3):
        self.window, self.keep, self.start = window, keep, start
        self.target = None
        self.entries = []          # (output sequence, key, duration, discontinuity)
        self.next_seq = 0
        self.dropped_discontinuities = 0
        self.cursor = {}           # source index -> last committed source sequence
        self.last = None           # last committed Segment
        self.last_source = None
        self.seen_names = []       # recent segment names at or before self.last on the active timeline
        self.edge_gap, self.edge_time = 0.0, time.monotonic()

    def _remember_name(self, name):
        if name not in self.seen_names:
            self.seen_names.append(name)
            if len(self.seen_names) > 48:
                self.seen_names = self.seen_names[-48:]

    def observe(self, index, playlist):
        """Track how far the output trails its source's live edge."""
        if index != self.last_source or self.last is None: return
        self.edge_gap = sum(s.duration for s in playlist.segments if s.seq > self.last.seq)
        self.edge_time = time.monotonic()
        for s in playlist.segments:
            if s.seq <= self.last.seq:
                self._remember_name(s.name)

    def next_by_name(self, playlist):
        """Find the exact next segment by shared segment name while the current stream still works."""
        if self.last is None or self.gap:
            return None
        names = [s.name for s in playlist.segments]
        if self.last.name not in names:
            return None
        index = names.index(self.last.name) + 1
        return playlist.segments[index] if index < len(playlist.segments) else None

    def next_by_program_date(self, playlist):
        """Find an adjacent segment for an optional switch while the current stream still works."""
        if self.last is None or self.last.pdt is None or self.gap:
            return None
        end = self.last.pdt + self.last.duration
        tolerance = min(.25, self.last.duration / 4)
        return next((s for s in playlist.segments if s.pdt is not None and abs(s.pdt - end) <= tolerance), None)

    def plan(self, index, playlist):
        """Segments to download next from this source, with their discontinuity flags."""
        segments = playlist.segments
        if not segments: return []
        if index == self.last_source and index in self.cursor:
            pending = [s for s in segments if s.seq > self.cursor[index]]
            # A provider that restarts its sequence numbering needs a fresh resume point.
            if pending or segments[-1].seq >= self.cursor[index]:
                return [(s, s.discontinuity) for s in pending]
        if self.last is None:
            return [(s, s.discontinuity) for s in segments[-self.start:]]
        names = [s.name for s in segments]
        if self.last.name in names:
            following = segments[names.index(self.last.name) + 1:]
            return [(s, s.discontinuity) for s in following]
        if any(name in self.seen_names for name in names):
            # Same segment-name timeline, but this source has not published self.last yet: wait instead of repeating.
            return []
        if self.last.pdt is not None and all(s.pdt is not None for s in segments):
            end = self.last.pdt + self.last.duration - .25
            window = max(30, 4 * playlist.target)
            following = [s for s in segments if s.pdt >= end]
            if following:
                if following[0].pdt - end < window:
                    return [(s, i == 0 or s.discontinuity) for i, s in enumerate(following)]
            elif 0 <= end - segments[-1].pdt < window:
                # Same program-date clock, but the next moment is not published yet: wait instead of repeating.
                return []
        # No shared names or clocks: keep the same distance from the live edge.
        gap = self.edge_gap + (time.monotonic() - self.edge_time)
        position, remaining = len(segments) - 1, segments[-1].duration
        while position > 0 and remaining + segments[position - 1].duration <= gap + .5:
            position -= 1; remaining += segments[position].duration
        return [(s, i == 0 or s.discontinuity) for i, s in enumerate(segments[position:])]

    def skip(self, index, segment):
        """Move past a segment no source could supply; the next one starts a discontinuity."""
        self.cursor[index], self.last, self.last_source = segment.seq, segment, index
        self.gap = True

    gap = False

    end_pts = None

    def needs_alignment(self, index, plan):
        """True when this plan starts on another source without a shared name or clock."""
        if not plan or self.last is None or index == self.last_source or self.end_pts is None: return False
        return bool(plan[0][1])

    def commit(self, index, segment, discontinuity, key, pts=None, key_url=None, key_iv=None):
        self.end_pts = (pts + round(segment.duration * 90000)) % (1 << 33) if pts is not None else None
        discontinuity = discontinuity or self.gap; self.gap = False
        self.entries.append((self.next_seq, key, segment.duration, bool(discontinuity and self.entries), key_url, key_iv))
        self.next_seq += 1
        if index != self.last_source and discontinuity:
            self.seen_names.clear()
        self.cursor[index], self.last, self.last_source = segment.seq, segment, index
        self._remember_name(segment.name)
        while len(self.entries) > self.keep:
            if self.entries.pop(0)[3]: self.dropped_discontinuities += 1

    def keys(self):
        return {entry[1] for entry in self.entries}

    def render(self, segment_url, init_url=None):
        shown = self.entries[-self.window:]
        if not shown: raise ValueError('no verified segments yet')
        hidden = self.entries[:len(self.entries) - len(shown)]
        target = self.target or max(1, math.ceil(max(e[2] for e in shown)))
        lines = ['#EXTM3U', '#EXT-X-VERSION:3',
                 f'#EXT-X-TARGETDURATION:{target}',
                 f'#EXT-X-MEDIA-SEQUENCE:{shown[0][0]}',
                 f'#EXT-X-DISCONTINUITY-SEQUENCE:{self.dropped_discontinuities + sum(e[3] for e in hidden)}']
        if shown[0][4]:
            # The key rule precedes EXT-X-MAP so an encrypted init section is covered by it.
            lines.append(self.key_line(shown[0]))
        if init_url is not None: lines.append(f'#EXT-X-MAP:URI="{init_url}"')
        rendered_key = shown[0][4]
        for entry in shown:
            _, key, duration, discontinuity, key_url, _ = entry
            # A switch between sources can change the key, so each segment names its own.
            if key_url != rendered_key:
                lines.append(self.key_line(entry) if key_url else '#EXT-X-KEY:METHOD=NONE')
                rendered_key = key_url
            if discontinuity: lines.append('#EXT-X-DISCONTINUITY')
            lines.append(f'#EXTINF:{duration:.3f},')
            lines.append(segment_url(key))
        return '\n'.join(lines) + '\n'

    @staticmethod
    def key_line(entry):
        return f'#EXT-X-KEY:METHOD=AES-128,URI="{entry[4]}"' + (f',IV={entry[5]}' if entry[5] else '')
