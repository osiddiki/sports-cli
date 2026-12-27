# Live relay failover

When live playback has a backup source, `sportscli/relay.py` (class `Merged`) switches
between the two sources and `sportscli/merge.py` (class `Timeline`) decides which segment
to play next. The promise: **the player never sees a moment of the game twice, never
goes back, and only jumps ahead past a segment that no source could supply.**

`verification/relay/RelayFailover.tla` models that in TLA+ and `verification/relay/check.sh`
model-checks it (TLC, every order of segments published, sources failing and recovering,
switches and skips, up to 6 segments with the backup one segment behind).

| Sources share | Verdict |
|---|---|
| Video timestamps (same encoder) | Holds: the relay realigns to the next moment or waits |
| Segment names | Holds: the relay continues after the last name or waits when the backup trails |
| Program dates | Holds: the relay continues at the next moment or waits when the backup trails |
| Nothing | Can repeat or skip ahead |

When a switch happens between sources sharing segment names or program dates and the new
source has not published the next moment yet, `Timeline.plan()` waits instead of falling
back to the live edge. `tests/test_relay_model.py` replays these paths on the real code.

## Slow sources and switching back

`Merged.steer()` makes every switch decision. Besides a stalled source, it leaves one whose last two
segments each took longer to download than they last: the playlist still advances, so the source looks
healthy, but the player's buffer drains. Failover is sticky: once playback has moved to a backup it
stays there unless that backup fails, because a primary that recovers and falls behind again would
bounce the viewer between two encoders at different times.

The only automatic return is to a source that is provably on the same timeline: shared segment names,
or transport-stream timestamps that matched (`Merged.exact`) when the backup took over. Even then both
feeds must stay healthy for `RETURN_AFTER` (90 s), and the session returns at most `MAX_RETURNS` (1)
time. A different encoder is never automatically returned to; failover back to the chosen source still
happens if the active backup fails. The model's `Return` action represents such a same-timeline return.

On a live NBA game (2026-11-04, StreamFree 1080p with its 540p copy as backup), a source made slower than
real time used to stall mpv about 10 s in 75 s with no switch, and a 15 s outage left playback on 540p for
the rest of the game. With `steer()` both switch without a stall, repeat or skip.

Broadcasts use about 6 s segments, and the relay's timeouts grow with them. At that length (`drill.py
--segment 6`) a primary slower than real time used to stall mpv for 37 s with a same-stream backup and
103 s with another encoder's, because two things held the switch back. A timed-out request on a kept-alive
connection was sent again, so every timeout cost double. And while one slow download held up the loop,
the backup's playlist went unreloaded, so `healthy()` judged it stalled and `switch()` refused it. Now a
timeout is never resent, a backup is judged as of its last reload, and the active source gets one try per
segment when a backup is ready. Every 6 s scenario below plays with no mpv stall. With another encoder as
backup, one hung segment now switches and replays about 5 s, where a second try used to get through.

## End-to-end drill and a live game

`verification/relay/drill.py` cuts a test stream, serves it as two live HLS sources on localhost,
merges them with the real relay, breaks the primary 20 s in, and measures what a player is offered
(seconds played twice, seconds skipped, longest wait) and, with `--mpv`, how headless mpv plays it.
Segment contents are known from how they were cut, so the numbers are in seconds of game time.

| Backup is | Primary fails by | Repeated | Skipped | Longest wait | mpv stalls |
|---|---|---|---|---|---|
| Same stream, same names | going down | 0 s | 0 s | 2.3 s | 0 |
| Same stream, renamed segments | going down | 0 s | 0 s | 2.5 s | 0 |
| Same stream | freezing, or its segments vanishing | 0 s | 0 s | 2.5 to 5 s | 0 |
| Other encoder | going down | 1.2 s | 0 s | 2.0 s | 0 |
| Other encoder | freezing | 0 s | 0.8 s | 4.1 s | 0 |
| Other encoder, 3 segments behind | going down | 5.2 s | 0 s | 2.0 s | 0 |
| Other encoder listed first, same stream second | going down | 0 s | 0 s | 2.5 s | 0 |

With 6 s segments (`--segment 6 --fault-at 30 --seconds 150 --mpv`, two runs on 2026-11-15):

| Backup is | Primary fails by | Repeated | Longest wait | mpv stalls before | mpv stalls now |
|---|---|---|---|---|---|
| Same stream | slower than real time | 0 s | 9.5 s | 2, 37 s | 0 |
| Same stream | one segment hanging 30 s | 0 s | 9.5 s | 0 | 0 |
| Same stream | every third segment slow | 0 s | 15 s | 0 | 0 |
| Other encoder | slower than real time | 5.2 s | 9.5 s | 1, 103 s | 0 |
| Other encoder | one segment hanging 30 s | 5.2 s | 9.5 s | 0 | 0 |
| Other encoder | every third segment slow | 5.2 s | 15 s | 0 | 0 |

Playback never froze in any case. When the sources share a clock the switch is invisible. With
another encoder the relay keeps the live-edge distance, so the viewer sees 1 to 5 s repeat or a
short skip, and mpv logs a timestamp jump at the seam.

## Lining up other encoders by sound (2026-12-18)

Free restreams of one broadcast run 1 to 30 s apart and share no segment names or clock, so the
live-edge fallback above replayed or skipped that much at every switch. Their audio is the same
commentary and crowd, though. `sportscli/audiosync.py` decodes recent audio of each source (ffmpeg,
else mpv), turns it into a curve of loudness changes at 100 frames a second, and cross-correlates
the curves. Matches are judged at 20 Hz, where frame jitter between two encodes averages out, and
placed at 10 ms. A match is kept only with a score of at least 0.5 that beats every delay more than a
second away by 0.12. The delay becomes a mapping between the two sources' timestamp clocks
(`Merged.sync`), which `align` uses like a shared clock. `_cut_at` then resumes in the segment holding
that moment, at the keyframe nearest it, so the error is at most half a keyframe interval.

`Merged._sync_loop` keeps the offsets current in the background (every 180 s once known). It keeps
its own audio-only copy of each source's last 90 s, apart from playback, so a switch does not reset
it. Program dates are no longer taken as proof of one timeline: two Bloomberg TV providers stamped
dates within 30 s of each other while showing moments 16 s apart, so only shared segment names skip
matching. A source left for stalling or a failed segment is, like a slow one, not gone back to for
speed. A flaky CNN source and a slow one had traded places every few seconds.

`verification/relay/live_sync.py` measures a real switch. It merges two providers of a channel or
game with the app's relay, cuts the primary off, records both sources directly with ffmpeg, and places
the output on each side of the switch in those recordings by sound.

| Live source pair | Providers apart | Before | After |
|---|---|---|---|
| CBS News 24/7, doms9 and Free-TV (2 s keyframes) | 9 s | about 9 s | replayed 0.9 s |
| Bloomberg TV, iptv-org and Free-TV (dates agree, sound 16 s apart) | 16 s | skipped 16.6 s | replayed 0.6 s |

The drill's cross-encoder rows now show 0.1 s repeated and 0.9 s skipped, or 1.3 s repeated and
0.1 s skipped, where they showed up to 5.3 s. The drill's backup has one keyframe every 2 s, so its
switches land up to about a second either side. The drill now identifies segments by their AAC
frames, which survive the relay's timestamp rewrite and cuts. The earlier hash of whole segments
read every cross-encoder segment as unknown.

Limits: a source with no audio, or a stretch of silence or music bed shared by everything, gives no
match. The switch then falls back to the live-edge distance as before. Sources showing different
broadcasts (home and away) never match, which is correct.

## Switches that looped or jumped about (2026-12-27)

Viewers still saw a lag switch replay seconds, jump around or trade between sources. A week of the server's
telemetry (55 switches) and live NFL games showed these causes, each now covered by `tests/test_switch_jumps.py`:

| Cause | Now |
|---|---|
| Playing again after 45 s idle judged sources by the playlists read before the pause and played a backup's 12 to 17 minute old segments | `Merged._resume` reads every playlist again first; a backup last read over `STALE` (45 s) ago is not healthy |
| Sound matching never started when every backup joined after playback began, so the offset was unknown | `start()` checks on every playlist request |
| A switch to an unmatched backup fell back to live-edge distance and jumped by however far the providers run apart | The relay matches the sound just played against what the backup lists (`_match_tail`, up to `MATCH_WAIT` 4 s) |
| A 3 to 4 s hiccup triggered a switch even when the landing was unknown | `leave()` gives a late source `PATIENCE` (2) target durations first, unless a backup lands on a known moment |
| Stalling sources traded places every 9 to 40 s | After two switches within `CALM` (60 s) each further one needs a longer stall |
| Time spent downloading counted as the source stalling; bursty publishers looked stalled | `lag()` counts only time a source was being asked; `window()` learns its rhythm |
| Two clocks close by chance were taken for one clock | A sound offset that disagrees by over 1 s wins |
| Waiting for a backup far behind froze playback for the whole distance | It waits only if the backup can catch up within `HOLD` (12 s) or its playlist is old, else repeats as little as possible |
| A provider hung on one request for 5 to 20 s and was taken for dead | `ask_again` sends the request a second time after 1.2 s (playlist) or 2.5 s or more (segment); a segment that hung is tried once more before an unplaced switch |
| A source that served the same segments again was played again | `_shown` drops them and moves to a backup; with none, playback goes on after three |

A source that is down, or whose segment fails, is still left at once. With no sound to match, or a source that
trails by more than `HOLD` as the only one left, a switch can still jump; the record says so.

Live NFL games on 2026-12-27, primary cut off after 60 s (`live_sync.py`, jump by the recordings unless noted):

| Game and pair | Apart | Old relay | New relay |
|---|---|---|---|
| Falcons, StreamFree and SportsBite | 12 to 23 s | 2 switches, -0.6 s at the cut | 1 switch, -1.4 s |
| Ravens, StreamFree and SportsBite | 16 s | 1 switch, -0.4 s, 10.7 s wait | 1 switch, -0.3 s, 7.9 s wait |
| Steelers, StreamFree and SportsBite | 51 s | -8.5, +8.5 and -19.8 s | never matched; 2 switches seen, jumps unknown; the backup published nothing for 56 s |
| Dolphins, StreamFree and SportsBite | unknown | not placed | -20.3 s by the relay's own record: the only backup trailed too far |

One run each, so provider luck is part of every row. The last two rows are what this does not solve.

`sports --report` starts with a line on source switches: how many and why, how many jumped over 1 s and 2 s,
how many went backwards, how many jumps are unknown, and how many went back to a source just left. Each
`relay_switch` event holds `reason`, `lag` (seconds late), `placed` (`names`, `clock`, `sound`, `sound, trailing`,
`dates`, `earlier switch` or `live edge`), `jump` (positive skipped, negative repeated), `waited` and `flap`. A jump
unknown at the switch follows as `relay_switch_jump` once the two sources are matched. `relay_repeat` is a
segment served twice and `relay_lag` a late spell that ended without a switch.

A live NBA game (probed read-only on 2026-11-04, 6 working sources, 15 pairs) shows which case is
common. Only two pairs could be spliced exactly: two NTV servers on the same clock with different
segment names, and StreamFree with NBA Monster, which share every segment name 4 s apart. The other
pairs differ by hundreds to tens of thousands of seconds, so a backup picked at random usually
falls in the "other encoder" rows.

So the app does not simply take the first backup that resolves. `App.merge_backup` bounds backup
resolution (`budget=1.5`, `grace=0.4`), hands every resolved candidate to `Relay.add_merged`, and
`Merged.prepare` starts on the chosen source as soon as its playlist loads. Backups get
`PREPARE_WAIT` (1 s) to load their playlists; any that miss it join in the background while the
primary plays. Ranking backups by clock reads only a bounded prefix of each newest segment
(`PROBE_BYTES`, 128 KiB, `PROBE_WAIT` 0.5 s) and runs in the background once every resolved source fits
in `max_sources`. The one that lines up with the primary (shared segment names, program dates within
30 s, or transport-stream clocks within 90 s) is preferred, else the first. If the selected source's
playlist cannot load, the first working resolved backup is promoted to the main source.

## How the relay moves between states

Rendered from the model with 4 segments; every rule holds when sources share video timestamps.

```mermaid
---
title: "Live relay with a backup source"
---
stateDiagram-v2
  state "Legend" as legend {
    lg0: degraded
    lg1: down
  }
  class lg0 orange
  class lg1 pink
  s0: Starting
  s1: Waiting to start
  s2: Playing from main
  s3: Main stalled, switching
  s4: Resuming on backup
  s5: Both sources stalled
  s6: Playing from backup
  s7: Backup stalled, switching
  s8: Resuming on main
  [*] --> s0
  s0 --> s1: a source stops advancing
  s0 --> s2: the first segment plays
  s1 --> s0: a source recovers or the relay switches source
  s2 --> s3: a source stops advancing
  s3 --> s2: a source recovers
  s3 --> s4: the relay switches source
  s3 --> s5: a source stops advancing
  s2 --> s5: a source stops advancing
  s0 --> s6: the first segment plays
  s4 --> s5: a source stops advancing
  s5 --> s3: a source recovers
  s5 --> s2: a source recovers
  s5 --> s4: a source recovers
  s5 --> s7: a source recovers
  s6 --> s5: a source stops advancing
  s4 --> s7: a source stops advancing
  s5 --> s6: a source recovers
  s4 --> s6: the matching segment plays or a segment fails everywhere and is skipped
  s7 --> s2: the relay switches source
  s7 --> s5: a source stops advancing
  s7 --> s4: a source recovers
  s6 --> s7: a source stops advancing
  s7 --> s6: a source recovers
  s7 --> s8: the relay switches source
  s8 --> s2: the matching segment plays or a segment fails everywhere and is skipped
  s8 --> s5: a source stops advancing
  s5 --> s8: a source recovers
  s8 --> s3: a source stops advancing
  s3 --> s6: the relay switches source
  s3 --> s8: a source recovers
  class s3 orange
  class s5 pink
  class s7 orange
```

## The repeat, as a path

With shared segment names and a backup one segment behind: play from main, main stalls,
switch, and the backup's newest segment is the one already played.

```mermaid
---
title: "Live relay with a backup source"
---
stateDiagram-v2
  state "Legend" as legend {
    lg0: ok
    lg1: degraded
    lg2: Breaks NoRepeat
    lg3: Path to the NoRepeat bug
  }
  class lg0 teal
  class lg1 orange
  class lg2 breaks
  class lg3 bugPath
  s0: Starting
  s1: Playing from main
  s2: Main stalled, switching
  s3: Resuming on backup
  s4: Playing from backup
  [*] --> s0
  s0 --> s0: Publish
  s0 --> s1: the first segment plays
  s1 --> s2: a source stops advancing
  s2 --> s3: the relay switches source
  s3 --> s4: the matching segment plays
  classDef breaks fill:#ffecee,stroke:#e72e3b,stroke-width:2.5px,color:#cd2834
  class s0 teal
  class s0 bugPath
  class s1 teal
  class s1 bugPath
  class s2 orange
  class s2 bugPath
  class s3 orange
  class s3 bugPath
  class s4 orange
  class s4 breaks
  class s4 bugPath
```

## Starting with several backups

`verification/relay/BackupChoice.tla` models the moment before any of the above: every source's playlist loads at once, and one backup is kept. It checks four promises over three backups of every kind, loading or failing in every order around the deadline (124,416 states):

- The stream never starts on a primary that did not load.
- A ready primary is never kept waiting past the deadline (`Merged.PREPARE_WAIT`, six seconds) for a backup that has not answered.
- The backup kept had loaded in time. A late one is never used.
- When a loaded backup lines up with the primary, the first such backup offered is kept. Otherwise the first that loaded is.

Two broken variants prove the check can fail: the old start, which waited for every playlist, breaks the second promise, and keeping the first loaded backup without comparing breaks the fourth. `tests/test_backup_choice_model.py` holds the real code to the same rule in 1,884 cases.

With one backup, every way the two playlists can arrive, drawn from the model by the `/statechart` skill (`verification/relay/choice-chart.cfg` and `choice-view.mjs`). Waiting past the deadline never happens: the primary starts alone and a backup that loads later is not used.

```mermaid
---
title: "Starting a live stream with a backup"
---
stateDiagram-v2
  state "Legend" as legend {
    lg0: ok
    lg1: degraded
    lg2: down
    lg3: wait
  }
  class lg0 teal
  class lg1 orange
  class lg2 pink
  class lg3 blue
  s0: Primary loading, backup loading
  s1: Primary failed, backup loading
  s2: Primary ready, backup loading
  s3: Primary loading, backup failed
  s4: Primary loading, backup ready
  s5: Primary failed: nothing plays
  s6: Primary failed, backup failed
  s7: Primary failed, backup ready
  s8: Primary ready, backup failed
  s9: Primary ready, backup ready
  s10: Playing the primary alone
  s11: Playing with the backup
  s12: Primary ready, backup loading, deadline reached
  [*] --> s0
  s0 --> s1: the primary's playlist fails
  s0 --> s2: the primary's playlist loads
  s0 --> s3: the backup's playlist fails
  s0 --> s4: the backup's playlist loads
  s1 --> s5: playback starts
  s1 --> s6: the backup's playlist fails
  s1 --> s7: the backup's playlist loads
  s2 --> s8: the backup's playlist fails
  s2 --> s9: the backup's playlist loads
  s3 --> s6: the primary's playlist fails
  s3 --> s8: the primary's playlist loads
  s4 --> s7: the primary's playlist fails
  s4 --> s9: the primary's playlist loads
  s6 --> s5: playback starts
  s7 --> s5: playback starts
  s8 --> s10: playback starts
  s9 --> s11: playback starts
  s2 --> s12: Tick
  s0 --> s12: the primary's playlist loads
  s12 --> s10: playback starts
  s12 --> s8: the backup's playlist fails
  s12 --> s9: the backup's playlist loads
  class s0 blue
  class s1 blue
  class s2 blue
  class s3 blue
  class s4 blue
  class s5 pink
  class s6 blue
  class s7 blue
  class s8 blue
  class s9 blue
  class s10 orange
  class s11 teal
  class s12 blue
```
