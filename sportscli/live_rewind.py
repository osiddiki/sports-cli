"""Bounded, session-owned HLS history for a live merged relay."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import shutil
import tempfile
import threading
import time


@dataclass(frozen=True)
class Entry:
    sequence: int
    key: str
    duration: float
    discontinuity: bool
    path: Path
    added_at: float
    size: int


class RewindBuffer:
    """An ordered HLS segment store with age and disk-size bounds."""

    def __init__(self, *, max_age=15 * 60, max_bytes=512 * 1024 * 1024):
        self.max_age = max_age
        self.max_bytes = max_bytes
        self.directory = Path(tempfile.mkdtemp(prefix='sports-cli-rewind-'))
        self.entries = deque()
        self.by_key = {}
        self.bytes = 0
        self.seconds = 0.0
        self.discontinuities_evicted = 0
        self.lock = threading.Lock()
        self.closed = False

    def add(self, sequence, key, duration, discontinuity, data):
        """Store one verified segment. Returns false when it cannot fit."""
        now = time.monotonic()
        if not data or len(data) > self.max_bytes or duration > self.max_age:
            return False
        with self.lock:
            if self.closed or key in self.by_key:
                return not self.closed
            path = self.directory / f'{sequence}.ts'
            try:
                self._evict(now, len(data), duration)
                path.write_bytes(data)
            except OSError:
                return False
            entry = Entry(sequence, key, duration, discontinuity, path, now, len(data))
            self.entries.append(entry)
            self.by_key[entry.key] = entry
            self.bytes += entry.size
            self.seconds += entry.duration
            return True

    def _evict(self, now, incoming_bytes=0, incoming_seconds=0):
        while self.entries and (now - self.entries[0].added_at > self.max_age
                                or self.bytes + incoming_bytes > self.max_bytes
                                or self.seconds + incoming_seconds > self.max_age):
            entry = self.entries[0]
            entry.path.unlink(missing_ok=True)
            self.entries.popleft()
            self.by_key.pop(entry.key, None)
            self.bytes -= entry.size
            self.seconds -= entry.duration
            self.discontinuities_evicted += int(entry.discontinuity)

    def playlist(self, segment_url, mode='rewind'):
        """Render a rolling playlist, without an ENDLIST marker."""
        with self.lock:
            self._evict(time.monotonic())
            if not self.entries:
                raise ValueError('rewind history unavailable')
            entries = tuple(self.entries)
            discontinuities, total = self.discontinuities_evicted, self.seconds
        target = max(1, math.ceil(max(entry.duration for entry in entries)))
        offset = -30.0 if mode == 'rewind' and total >= 30.0 else 0.0
        lines = ['#EXTM3U', '#EXT-X-VERSION:3', f'#EXT-X-TARGETDURATION:{target}',
                 f'#EXT-X-MEDIA-SEQUENCE:{entries[0].sequence}',
                 f'#EXT-X-START:TIME-OFFSET={offset:.3f},PRECISE=YES']
        if discontinuities:
            lines.append(f'#EXT-X-DISCONTINUITY-SEQUENCE:{discontinuities}')
        for entry in entries:
            if entry.discontinuity:
                lines.append('#EXT-X-DISCONTINUITY')
            lines.extend((f'#EXTINF:{entry.duration:.3f},', segment_url(entry.key)))
        return '\n'.join(lines) + '\n'

    def segment(self, key):
        with self.lock:
            try:
                self._evict(time.monotonic())
                entry = self.by_key.get(key)
                if entry is None:
                    raise ValueError('segment expired')
                return entry.path.read_bytes()
            except OSError as exc:
                raise ValueError('segment expired') from exc

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.entries.clear()
            self.by_key.clear()
            self.bytes = 0
            self.seconds = 0.0
        shutil.rmtree(self.directory, ignore_errors=True)
