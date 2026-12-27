"""What happened during playback, kept on this computer so a problem can be looked into afterwards.

Events go to one JSON line each in `telemetry/events-YYYYMMDD.jsonl` beside the config file (owner-only,
14 days, 64 MB in all). Nothing is sent anywhere. URLs keep only their host and a short hash, and fields
that could hold a secret (tokens, cookies, headers) are dropped, so the files can be shared to debug.
`sports --report` summarizes them; the phone page adds what its player saw through `api/telemetry`.
"""
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import threading
import time
import urllib.parse

KEEP_DAYS = 14
MAX_BYTES = 64 * 1024 * 1024
RUN = f'{os.getpid():x}{int(time.time()) & 0xffff:04x}'  # ties one run's events together
SECRET = re.compile(r'token|cookie|header|auth|password|secret|key_url|sig', re.I)
URL = re.compile(r'https?://[^\s"\'<>]+')
_lock = threading.Lock()


def folder():
    from . import app  # read at use: tests point app.CONFIG at a temporary folder
    return app.CONFIG.with_name('telemetry')
_pruned = False


def scrub_url(url):
    """host#hash: enough to tell sources apart, nothing that opens them."""
    parts = urllib.parse.urlsplit(url)
    digest = hashlib.sha256(url.encode('utf8', 'replace')).hexdigest()[:8]
    return f'{parts.hostname or "?"}#{digest}'


def scrub_text(text, limit=300):
    return URL.sub(lambda m: scrub_url(m.group(0)), str(text))[:limit]


def _clean(value, depth=0):
    if isinstance(value, str): return scrub_text(value)
    if isinstance(value, bool) or value is None or isinstance(value, int): return value
    if isinstance(value, float): return round(value, 3)
    if isinstance(value, dict) and depth < 3:
        return {str(k)[:40]: _clean(v, depth + 1) for k, v in list(value.items())[:40] if not SECRET.search(str(k))}
    if isinstance(value, (list, tuple)) and depth < 3: return [_clean(v, depth + 1) for v in list(value)[:40]]
    return scrub_text(repr(value), 120)


def _prune():
    global _pruned
    _pruned = True
    files = sorted(folder().glob('*'), key=lambda p: p.stat().st_mtime, reverse=True)
    cutoff, total = time.time() - KEEP_DAYS * 86400, 0
    for path in files:
        try:
            size = path.stat().st_size
            if path.stat().st_mtime < cutoff or total + size > MAX_BYTES: path.unlink()
            else: total += size
        except OSError:
            pass


def _open(path):
    folder().mkdir(parents=True, exist_ok=True)
    try: os.chmod(folder(), 0o700)
    except OSError: pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    return os.fdopen(fd, 'a', encoding='utf8')


def event(kind, /, **fields):
    """Record one event. Never raises: telemetry must not get in the way of playback."""
    if os.environ.get('SPORTS_TELEMETRY') == '0': return
    record = {'t': dt.datetime.now().astimezone().isoformat(timespec='milliseconds'), 'run': RUN, 'kind': kind}
    record.update({k: v for k, v in _clean(fields).items() if k not in record})
    try:
        line = json.dumps(record, separators=(',', ':'), default=str) + '\n'
        with _lock:
            if not _pruned: _prune()
            with _open(folder() / f'events-{dt.date.today():%Y%m%d}.jsonl') as out: out.write(line)
    except (OSError, ValueError, TypeError):
        pass


# mpv ---------------------------------------------------------------------------------------------
# Lines of mpv's log worth keeping, by what they say about playback.
MPV_SIGNS = (
    ('audio_decode', re.compile(r'Error decoding audio|channel element .* is not allocated')),
    ('video_decode', re.compile(r'\[ffmpeg/video\].*(error|corrupt|concealing|co located POCs)', re.I)),
    ('audio_pts_reset', re.compile(r'Invalid audio PTS|audio timestamp reset')),
    ('video_pts_jump', re.compile(r'Invalid video timestamp|video PTS.*jump|timestamp discontinuity', re.I)),
    ('buffering', re.compile(r'Enter buffering|paused for cache', re.I)),
    ('dropped_frames', re.compile(r'Dropped|frame.?drop', re.I)),
    ('network', re.compile(r'(HTTP error|Connection|timed out|Failed to open|Will reconnect|Stream ends prematurely)', re.I)),
    ('hwdec', re.compile(r'Using hardware decoding|Using software decoding|hwdec.*(fail|not)', re.I)),
)


def mpv_log_path():
    try:
        folder().mkdir(parents=True, exist_ok=True)
        return folder() / f'mpv-{RUN}-{int(time.time())}.log'
    except OSError:
        return None


def summarize_mpv_log(path, keep_lines=60):
    """Count what mpv's log says went wrong; keep only the warning lines (scrubbed) and drop the rest."""
    counts, kept, first = {}, [], {}
    try:
        with open(path, encoding='utf8', errors='replace') as log:
            for line in log:
                level = line[line.find('][') + 2:line.find('][') + 3] if '][' in line else ''
                for name, pattern in MPV_SIGNS:
                    if pattern.search(line):
                        counts[name] = counts.get(name, 0) + 1
                        first.setdefault(name, scrub_text(line.strip(), 200))
                        break
                if level in ('e', 'w', 'f') and len(kept) < keep_lines: kept.append(scrub_text(line.rstrip(), 300))
    except OSError:
        return {}
    try:
        with _open(path.with_suffix('.warn.log')) as out: out.write('\n'.join(kept) + ('\n' if kept else ''))
        path.unlink()
    except OSError:
        pass
    return {'counts': counts, 'first': first}


# Reading back ------------------------------------------------------------------------------------
def read(hours=24):
    since = time.time() - hours * 3600
    rows = []
    for path in sorted(folder().glob('events-*.jsonl')):
        try:
            if path.stat().st_mtime < since: continue
            with open(path, encoding='utf8') as file:
                for line in file:
                    try: row = json.loads(line)
                    except ValueError: continue
                    try: stamp = dt.datetime.fromisoformat(row['t']).timestamp()
                    except (KeyError, ValueError): continue
                    if stamp >= since: rows.append(row)
        except OSError:
            continue
    return rows


def switch_summary(rows):
    """One line on how changes of source went: how many, how far the picture jumped, how many went back."""
    switches = [dict(row) for row in rows if row['kind'] == 'relay_switch' and 'placed' in row]
    old = sum(row['kind'] == 'relay_switch' and 'placed' not in row for row in rows)
    # A jump that could not be told at the switch arrives later, once the two sources are matched.
    for row in rows:
        if row['kind'] != 'relay_switch_jump': continue
        for switch in reversed(switches):
            if all(switch.get(k) == row.get(k) for k in ('run', 'sid', 'frm', 'to')) and switch['t'] <= row['t']:
                switch['jump'] = row.get('jump'); break
    if not switches: return f'Source switches: {old}, recorded before jumps were measured' if old else ''
    jumps = [switch['jump'] for switch in switches if switch.get('jump') is not None]
    reasons = {}
    for switch in switches: reasons[switch.get('reason')] = reasons.get(switch.get('reason'), 0) + 1
    repeats = sum(row['kind'] == 'relay_repeat' for row in rows)
    parts = [f'{len(switches)} ({", ".join(f"{reason} {n}" for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]))})',
             f'jumped over 1 s: {sum(abs(j) > 1 for j in jumps)}', f'over 2 s: {sum(abs(j) > 2 for j in jumps)}',
             f'backwards: {sum(j < -.5 for j in jumps)}', f'jump unknown: {len(switches) - len(jumps)}',
             f'back to a source just left: {sum(bool(switch.get("flap")) for switch in switches)}',
             f'repeated segments: {repeats}']
    if old: parts.append(f'{old} older without details')
    return 'Source switches: ' + '; '.join(parts)


def report(hours=24):
    """A plain summary of recent playback: what played, how it switched, and what went wrong."""
    rows = read(hours)
    if not rows: return f'No playback recorded in the last {hours} hours. ({folder()})'
    lines = [f'Playback in the last {hours} hours ({len(rows)} events, {folder()})']
    kinds = {}
    for row in rows: kinds[row['kind']] = kinds.get(row['kind'], 0) + 1
    lines.append('  ' + ', '.join(f'{k} {n}' for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])))
    summary = switch_summary(rows)
    if summary: lines.append('  ' + summary)
    head = len(lines)
    for row in rows:
        kind = row['kind']
        if kind in ('play', 'player_exit', 'relay_switch', 'relay_rebase', 'relay_short_segments', 'relay_skip',
                    'relay_switch_jump', 'relay_repeat', 'relay_lag',
                    'client_error', 'client_stall', 'client_start', 'client_jump', 'client_reconnect', 'client_lighter', 'client_hls_error', 'screen', 'tv_link', 'web_play'):
            detail = ' '.join(f'{k}={v}' for k, v in row.items() if k not in ('t', 'run', 'kind'))
            lines.append(f"{row['t'][5:19].replace('T', ' ')}  {kind:20} {detail}"[:320])
    return '\n'.join(lines[:head] + lines[head:][-200:])  # the summary stays however long the list is
