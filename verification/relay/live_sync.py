"""Live check of backup failover between two real providers: how far does the game jump at the switch?

Resolves a TV channel or a live game the way the app does, keeps two sources that share no segment
names (different providers) and show one broadcast, merges them with the app's relay, cuts the primary
off part way through, and measures every switch. ffmpeg records both sources straight from the
providers for the whole run. The merged output just before a switch is placed in one recording and
just after it in the other, by sound, and the recordings are placed against each other. What is left
over is the jump.

    python3 verification/relay/live_sync.py --tv "CBS News 24/7"
    python3 verification/relay/live_sync.py --game nba:Knicks
    python3 verification/relay/live_sync.py --tv "Bloomberg TV" --seconds 120 --fault-at 60

Positive jump means seconds skipped, negative means seconds played twice. Needs ffmpeg and a network
that reaches the providers. Nothing is saved outside a temporary folder, which is deleted.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from sportscli import app, audiosync, merge, relay, tv  # noqa: E402


def log(*parts):
    print(time.strftime('%H:%M:%S'), *parts, file=sys.stderr, flush=True)


def candidates(player, args):
    """(name, url, headers) for each resolvable source of the chosen channel or game."""
    if args.tv:
        channels, _ = tv.directory()
        channel = next((item for item in channels if tv.matches(item, args.tv) and len(item.sources) > 1), None)
        if channel is None: sys.exit(f'No TV channel with several sources matches {args.tv!r}')
        log('Channel', channel.name, f'({len(channel.sources)} sources)')
        feeds = [app.Feed(s.provider, s.label, url=s.url, kind=s.kind, headers=dict(s.headers),
                          metadata={'referer': s.referer} if s.referer else {}) for s in channel.sources]
    else:
        league, _, team = args.game.partition(':')
        games = app.get_games(league=league)
        game = next((g for g in games if team.casefold() in g.home.casefold() or team.casefold() in g.away.casefold()), None)
        if game is None: sys.exit(f'No {league} game today matches {team!r}')
        log('Game', game.title, game.state)
        feeds, _ = app.fetch_feeds(game, dict(player.config))
        side = args.side
        feeds = [f for f in feeds if f.kind != 'web' and (side is None or f.side in (side, 'unknown'))]
    for feed in feeds:
        try: url, headers = player.resolve_feed(feed)
        except Exception as exc:  # noqa: BLE001 - providers fail in many ways
            log('  skip', feed.source, feed.label, type(exc).__name__); continue
        yield f'{feed.source} {feed.label}', url, headers, getattr(feed, 'side', 'unknown')


def media_playlist(url, headers):
    request = urllib.request.Request(url, headers=headers)
    text = urllib.request.urlopen(request, timeout=15).read().decode('utf-8', 'replace')
    chosen = merge.variant_url(text, url)
    if chosen:
        text = urllib.request.urlopen(urllib.request.Request(chosen, headers=headers), timeout=15).read().decode('utf-8', 'replace')
        url = chosen
    return url, merge.parse_media(text, url)


def working(player, args):
    """Sources whose media playlist loads and is plain transport stream."""
    found = []
    for name, url, headers, side in candidates(player, args):
        try: _, playlist = media_playlist(url, headers)
        except Exception as exc:  # noqa: BLE001
            log('  skip', name, type(exc).__name__); continue
        if playlist.key or playlist.init or not playlist.segments:
            log('  skip', name, 'encrypted or fMP4'); continue
        found.append({'name': name, 'url': url, 'headers': headers, 'playlist': playlist, 'side': side})
        log('  ok', name)
    return found


def pairs(found):
    """Every pair from different providers (no shared segment names) showing one broadcast, as the app pairs them."""
    for i, first in enumerate(found):
        for second in found[i + 1:]:
            if 'unknown' not in (first['side'], second['side']) and first['side'] != second['side']: continue
            if not {s.name for s in first['playlist'].segments} & {s.name for s in second['playlist'].segments}:
                yield first, second


try: HLS_OPTIONS = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'demuxer=hls'], capture_output=True, text=True).stdout
except OSError: HLS_OPTIONS = ''


def record(url, headers, output, stop):
    header_text = ''.join(f'{k}: {v}\r\n' for k, v in headers.items() if k != 'User-Agent')
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-user_agent', headers.get('User-Agent', app.UA)]
    if header_text: cmd += ['-headers', header_text]
    # Newer ffmpeg refuses playlists whose segments have unusual names, which left the recording empty.
    if 'extension_picky' in HLS_OPTIONS: cmd += ['-extension_picky', '0']
    cmd += ['-allowed_extensions', 'ALL', '-i', url, '-vn', '-c:a', 'copy', '-f', 'mpegts', str(output)]
    # No inherited output: a recorder outliving this script must not hold a caller's pipe open.
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    stop.wait()
    process.terminate()
    try: process.wait(10)
    except subprocess.TimeoutExpired: process.kill()


def curve_of(data):
    return audiosync._settle(audiosync.loudness(audiosync.decode(data) or []))


def locate(chunk_bytes, reference):
    """Seconds into reference where chunk's audio starts, with the match score; or None."""
    found = audiosync.best_lag(curve_of(chunk_bytes), reference)
    return found and (found[0], found[1])


def measure_switch(output, at, recordings, gaps, window):
    """Seconds the game jumped where output[at] follows output[at - 1] from another source."""
    a, b = output[at - 1][2], output[at][2]
    before, total, index = [], 0.0, at - 1
    while index >= 0 and output[index][2] == a and total < window:
        before.insert(0, index); total += output[index][0]; index -= 1
    after, total, index = [], 0.0, at
    while index < len(output) and output[index][2] == b and total < window:
        after.append(index); total += output[index][0]; index += 1
    x = locate(b''.join(output[i][1] for i in before), recordings[a])
    y = locate(b''.join(output[i][1] for i in after), recordings[b])
    if (a, b) not in gaps:
        found = audiosync.best_lag(recordings[a], recordings[b], max_lag=90)
        gaps[(a, b)] = found and found[0]
    gap = gaps[(a, b)]
    out = {'from': a, 'to': b, 'before_in_recording': x and round(x[0], 2), 'after_in_recording': y and round(y[0], 2),
           'recordings_apart_s': gap if gap is None else round(gap, 2)}
    if x and y and gap is not None:
        jump = y[0] - (x[0] + sum(output[i][0] for i in before) + gap)
        out['jump_s'] = round(jump, 2)
        out['verdict'] = 'seamless' if abs(jump) <= .5 else (f'skipped {jump:.1f}s' if jump > 0 else f'replayed {-jump:.1f}s')
    else:
        out['verdict'] = 'could not place the audio'
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument('--tv', help='live TV channel name')
    where.add_argument('--game', help='league:team, for a live game')
    parser.add_argument('--side', choices=('home', 'away'), help='keep one broadcast of a game')
    parser.add_argument('--seconds', type=int, default=150, help='how long the merged stream runs (default 150)')
    parser.add_argument('--fault-at', type=int, default=80, help='seconds before the primary is cut off (default 80)')
    parser.add_argument('--window', type=float, default=10, help='seconds of output compared each side of the switch')
    args = parser.parse_args()
    if not shutil.which('ffmpeg'): sys.exit('ffmpeg is required')
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # run the cleanup below when timed out
    player = app.App(None, app.load_config())
    work = pathlib.Path(tempfile.mkdtemp(prefix='live-sync-'))
    stop = threading.Event()
    try:
        server = player.get_relay()
        for primary, backup in pairs(working(player, args)):
            merged_url, usable = server.add_merged([(primary['url'], primary['headers']), (backup['url'], backup['headers'])])
            if merged_url: break
            log('  pair did not merge:', primary['name'], '+', backup['name'])
        else:
            sys.exit('Found no two working sources from different providers')
        log('Pair:', primary['name'], '+', backup['name'])
        sources = (primary, backup)
        recorders = []
        for index, source in enumerate(sources):
            thread = threading.Thread(target=record, args=(source['url'], source['headers'], work / f'{index}.ts', stop), daemon=True)
            thread.start(); recorders.append(thread)
        session = next(s for s in server.merged.values() if merged_url.endswith(s.sid + '.m3u8'))
        cut = {'at': None}
        original_fetch = session.fetch
        def fetch(source, url, *a, **k):
            if cut['at'] is not None and source is session.sources[cut['victim']]: raise OSError('cut off by live_sync')
            return original_fetch(source, url, *a, **k)
        session.fetch = fetch
        arrived = []  # when each output segment became available
        owner = {}  # output segment key -> source index that supplied it
        original_commit = session.timeline.commit
        def commit(index, segment, discontinuity, key, *a, **k):
            owner[key] = index; arrived.append(time.monotonic())
            return original_commit(index, segment, discontinuity, key, *a, **k)
        session.timeline.commit = commit
        began, output, seen, cut_index, known_at_cut = time.monotonic(), [], set(), None, None
        while time.monotonic() - began < args.seconds:
            elapsed = time.monotonic() - began
            if cut['at'] is None and elapsed >= args.fault_at:
                cut['at'], cut_index = elapsed, len(output)
                cut['victim'] = session.active  # whichever source is playing, even if a switch came earlier
                known_at_cut = session.sync_shift(cut['victim'], 1 - cut['victim']) is not None
                log(f'Cutting off source {cut["victim"]};', 'audio offset known' if session.sync_shift(0, 1) is not None
                    else 'audio offset NOT known yet', f'(playing source {session.active})')
            try: text = urllib.request.urlopen(merged_url, timeout=25).read().decode()
            except OSError: time.sleep(.5); continue
            for line in text.splitlines():
                if line.startswith('#EXTINF:'): duration = float(line[8:].split(',')[0])
                elif line.startswith('http') and line not in seen:
                    seen.add(line)
                    try: data = urllib.request.urlopen(line, timeout=25).read()
                    except OSError: continue
                    output.append((duration, data, owner.get(line.rsplit('/', 1)[-1][:-3])))
            time.sleep(1)
        stop.set()
        for thread in recorders: thread.join(15)
        recordings = {i: curve_of((work / f'{i}.ts').read_bytes() if (work / f'{i}.ts').exists() else b'') for i in range(2)}
        switches = [i for i in range(1, len(output)) if None not in (output[i - 1][2], output[i][2]) and output[i - 1][2] != output[i][2]]
        gaps = {}
        ends = [t - began for t in arrived] + [args.seconds]
        waits = [b - max(a, cut['at'] or 0) for a, b in zip(ends, ends[1:]) if b > (cut['at'] or 0)]
        result = {'pair': [primary['name'], backup['name']], 'relay_switches': session.switches,
                  'offset_known_at_cut': known_at_cut,
                  'longest_wait_after_cut_s': round(max(waits, default=0), 1), 'recorded_s': [len(c) // audiosync.HZ for c in recordings.values()], 'audio_offset_known_at_end': session.sync_shift(0, 1) is not None,
                  'switches': [dict(measure_switch(output, i, recordings, gaps, args.window),
                                    after_cut=cut_index is not None and i >= cut_index) for i in switches]}
        print(result)
    finally:
        stop.set()
        player.close()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()
