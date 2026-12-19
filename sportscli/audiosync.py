"""Line up two live sources of one broadcast by their sound.

Restreams of a game from different providers share no segment names, program-date clock or
transport-stream clock, so the relay cannot tell from their playlists or timestamps how far apart they
are; switching between them replays or skips seconds of play. Their audio is the same commentary and
crowd, though, only delayed. This decodes a stretch of each to a loudness curve and finds the delay at
which the curves agree best, then states it as a mapping between the two sources' timestamp clocks,
which the relay's existing realignment uses directly.

Decoding uses ffmpeg when installed and otherwise mpv, which the app already requires; the matching
itself is plain Python.
"""
from __future__ import annotations

import array
import math
import os
import shutil
import subprocess
import tempfile

from . import merge

RATE = 8000        # decoded samples per second; loudness needs no more
HZ = 100           # loudness frames per second: 10 ms resolution
COARSE = 5         # frames averaged per coarse step (20 Hz) for the full search
MIN_OVERLAP = 6.0  # seconds both curves must share at a candidate delay
MIN_SCORE = 0.5    # correlation the best delay needs
MIN_MARGIN = 0.12  # how far it must beat the best delay more than a second away


def decoder():
    """The command-line decoder available here, or None."""
    for name in ('ffmpeg', 'mpv'):
        path = shutil.which(name)
        if path: return name, path
    return None


def decode(data, timeout=20):
    """Mono 16-bit samples at RATE from a transport-stream chunk, or None when it has no decodable audio."""
    found = decoder()
    if found is None or not data: return None
    name, path = found
    if name == 'ffmpeg':
        try:
            result = subprocess.run([path, '-nostdin', '-v', 'error', '-i', 'pipe:0', '-vn', '-ac', '1', '-ar', str(RATE),
                                     '-f', 's16le', 'pipe:1'], input=data, capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        raw = result.stdout
    else:
        directory = tempfile.mkdtemp(prefix='sports-sync-')
        try:
            source, output = os.path.join(directory, 'in.ts'), os.path.join(directory, 'out.pcm')
            with open(source, 'wb') as handle: handle.write(data)
            try:
                subprocess.run([path, '--no-config', '--really-quiet', '--vid=no', '--sid=no', '--untimed', '--ao=pcm',
                                f'--ao-pcm-file={output}', '--ao-pcm-waveheader=no', '--audio-format=s16',
                                f'--audio-samplerate={RATE}', '--audio-channels=mono', source],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError):
                return None
            try:
                with open(output, 'rb') as handle: raw = handle.read()
            except OSError:
                return None
        finally:
            shutil.rmtree(directory, ignore_errors=True)
    raw = raw[:len(raw) // 2 * 2]
    if len(raw) < RATE * 2: return None
    samples = array.array('h'); samples.frombytes(raw)
    return samples


def loudness(samples, rate=RATE, hz=HZ):
    """Change in log loudness per frame: what makes speech and crowd moments recognisable, whatever the volume."""
    step = rate // hz
    levels = []
    for start in range(0, len(samples) - step + 1, step):
        total = 0
        for value in samples[start:start + step]: total += value * value
        levels.append(math.log10(total / step + 1.0))
    return [max(0.0, b - a) for a, b in zip(levels, levels[1:])] + [0.0] if levels else []


def _pool(curve, size):
    return [sum(curve[i:i + size]) / size for i in range(0, len(curve) - size + 1, size)]


def _correlate(a, b, lag, min_overlap):
    """Pearson correlation of a[i] with b[i + lag] over their overlap; None when the overlap is too short."""
    start, end = max(0, -lag), min(len(a), len(b) - lag)
    n = end - start
    if n < min_overlap: return None
    sa = sb = saa = sbb = sab = 0.0
    for i in range(start, end):
        x, y = a[i], b[i + lag]
        sa += x; sb += y; saa += x * x; sbb += y * y; sab += x * y
    va, vb = saa - sa * sa / n, sbb - sb * sb / n
    if va <= 1e-12 or vb <= 1e-12: return None
    return (sab - sa * sb / n) / math.sqrt(va * vb)


def best_lag(a, b, hz=HZ, max_lag=None):
    """Delay in seconds at which b repeats a (b at t + lag sounds like a at t), and how sure: (lag, score, margin).

    Every delay is scored at 1/COARSE resolution, where frame-level jitter between two encodes averages
    out; that score decides whether the match is trusted. Full resolution only places it to 10 ms.
    Returns None when the curves are too short, flat, or agree about as well at another delay.
    """
    ca, cb = _pool(a, COARSE), _pool(b, COARSE)
    coarse_hz = hz / COARSE
    need = int(MIN_OVERLAP * coarse_hz)
    limit = int(max_lag * coarse_hz) if max_lag is not None else max(len(ca), len(cb))
    scores = {}
    for lag in range(max(-len(ca) + need, -limit), min(len(cb) - need, limit) + 1):
        score = _correlate(ca, cb, lag, need)
        if score is not None: scores[lag] = score
    if not scores: return None
    peak = max(scores, key=scores.get)
    score = scores[peak]
    rival = max((s for lag, s in scores.items() if abs(lag - peak) > coarse_hz), default=-1.0)
    if score < MIN_SCORE or score - rival < MIN_MARGIN: return None
    fine, best, best_score = int(MIN_OVERLAP * hz), peak * COARSE, -2.0
    for lag in range(peak * COARSE - 2 * COARSE, peak * COARSE + 2 * COARSE + 1):
        value = _correlate(a, b, lag, fine)
        if value is not None and value > best_score: best, best_score = lag, value
    return best / hz, score, score - rival


def _settle(curve, hz=HZ):
    """Blank each end, where decoder start-up and cut-offs make onsets of their own, and cap outliers."""
    edge = hz // 4
    curve = list(curve)
    if len(curve) <= 4 * edge: return curve
    for i in list(range(edge)) + list(range(len(curve) - edge, len(curve))): curve[i] = 0.0
    ordered = sorted(curve)
    cap = ordered[int(len(ordered) * .99)]
    return [min(value, cap) for value in curve] if cap > 0 else curve


class Chunk:
    """Consecutive segments of one source, decoded together: loudness curve plus its first audio timestamp."""
    __slots__ = ('curve', 'start_pts')

    def __init__(self, curve, start_pts):
        self.curve, self.start_pts = curve, start_pts


def chunk(datas):
    """Decode consecutive transport-stream segments into a Chunk, or None when they carry no usable audio."""
    if not datas: return None
    start = merge.first_audio_pts(datas[0])
    if start is None: return None
    samples = decode(b''.join(datas))
    if samples is None: return None
    return Chunk(_settle(loudness(samples)), start)


def clock_offset(main, other):
    """(main_pts - other_pts) mod 2**33 for the same moment in both chunks, with the match score; or None."""
    found = best_lag(main.curve, other.curve)
    if found is None: return None
    lag, score, _ = found
    # main at start_main + t is other at start_other + t + lag.
    delta = main.start_pts - other.start_pts - round(lag * 90000)
    return delta % merge.PTS_MOD, score
