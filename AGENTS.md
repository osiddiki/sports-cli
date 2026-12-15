# Agent and developer setup

This repository is a Python terminal app for discovering and playing sports streams and replays, on macOS, Linux and Windows. Use Python 3.9 or newer. The app itself uses the standard library, plus `windows-curses` and `tzdata` on Windows; mpv is the default player. IINA is an optional macOS player and Celluloid is an optional Linux player. The PPV resolver is a separate Node.js 20+ checkout installed by `./setup.sh` into the ignored `resolver/` directory.

## Setting it up for someone who doesn't use a terminal

When a person asks you to install, run, update or fix Sports CLI for them, assume they have never used a terminal, GitHub or Git. They need no GitHub account. Do the work yourself, explain each step in one plain sentence, and leave them with the app open.

If they would rather click than have you run commands, point them to the double-click installers in README's Install section.

1. **Explain, then ask once.** Tell them what will be installed and why, from the list in README's Install section: Sports CLI, plus whichever of mpv (the video player), Python and, on a Mac, Homebrew are missing. Check with `command -v mpv python3 brew`. Ask before installing. Their yes lets you pass `--yes` (`-Yes` on Windows).
2. **Install.** On macOS or Linux, run `curl -fsSL https://raw.githubusercontent.com/osiddiki/sports-cli/main/install.sh | sh -s -- --yes`. On Windows, run `irm https://raw.githubusercontent.com/osiddiki/sports-cli/main/install.ps1 | iex` in PowerShell. Add PPV sources (`--ppv`) or the ad detector (`--ads`) only when they ask for them.
3. **Passwords are theirs to type.** Homebrew and Linux package managers ask for the computer's password. Never ask for it, type it or store it. If your shell can't show them the prompt, open a Terminal window running the same command so they can type it there. On a Mac, use `osascript -e 'tell application "Terminal" to do script "<command>"'`. Tell them nothing appears on screen while they type a password, and that this is normal.
4. **Check it worked.** Run `~/.local/bin/sports --list --tv`, or `sports --list --tv` once the command's folder is on `PATH`. It should print channels. If it reports something missing, run the command it names, such as `sports --setup`.
5. **Open the app for them.** The app is a full-screen program that needs a real terminal window, so you can't run it inside your own tool calls. On a Mac, run `osascript -e 'tell application "Terminal" to do script "sports"'`. On Linux, open their terminal app with `sports`. On Windows, start `wt sports` or a new PowerShell window. Then teach them three things: arrow keys and Enter to choose, Esc to go back, and `q` to quit. `?` shows the rest.
6. **Later requests.** "Update it" means `sports --update`; their settings stay. "Video doesn't play" means checking `sports --setup`, then trying another source on the Sources screen. "Remove it" means `sports --uninstall`, which lists what it removes and asks for Enter (the double-click uninstallers in README do the same). Tell them what it lists before they confirm.

Keep it this simple for them. Don't clone with Git, edit files, or run the developer checks below unless they ask to change the app.

## Development

Run the local checks from the repository root:

```sh
python3 -m unittest -v
python3 -m py_compile sports-cli sportscli/*.py sportscli/tools/*.py
sh -n setup.sh install.sh uninstall.sh installers/*.command installers/publish.sh
(cd native && cargo build --release)   # only when native/ changed
```

Before a commit, run `scripts/gate.sh`: it runs the unit tests and compile check, then every verification skill that covers the files changed (screen walks and app recipes, the installer drive, the relay and native-window models). Work written by a subagent lands only after it passes.

To prove a change in the real app, use the project skill `.claude/skills/verify-sports-cli` (a pseudo-terminal driver with a feature map); `scripts/run_all.sh` drives every mapped feature and needs a network without a sandbox proxy. Run `./sports-cli` in a terminal, or `./sports-cli --list --league nba` for non-interactive output. Live provider tests depend on current games, upstream availability, and network access; keep deterministic fixtures in the unit tests and report which real-player or live checks were possible.

To prove the installer, the failed-install help message and the uninstaller in a throwaway home folder, run the project skill `.claude/skills/verify-install` (`scripts/drive.sh`, about 30 seconds).

To recheck screens and keys the same way each time, run the scripted walks in the project skill `.claude/skills/walk-sports-cli`; its ledger records each step's screen, key or click, and what showed.

## Code map

- `install.sh` (macOS, Linux) and `install.ps1` (Windows, through winget): the one-command installers for non-developers. They install only missing pieces (Homebrew on a Mac, Python, mpv; Node.js only with `--ppv`/`-Ppv`; a detector-compatible Python and the ad model only with `--ads`/`-Ads`), unpack the app without Git, and write the `sports` launcher. When an install fails, they save `~/sports-cli-help.txt`, a message an AI assistant can act on (failed step, error, system, last log lines, no home path), copy it to the clipboard, and name chatgpt.com, claude.ai and gemini.google.com; they call no LLM themselves. The launcher sets `SPORTS_CLI_COMMAND` so missing-piece messages name `sports --setup`, `--setup-ppv` or `--setup-ads`. Windows has no `setup.sh`; `install.ps1` does its work itself.
- `uninstall.sh` and `uninstall.ps1`: remove everything the installers made (app, launcher, Applications/Start menu entry, settings, check cache, ad detector, the PATH line), leaving mpv and Python. The launcher's `--uninstall` runs them.
- `.gitattributes` keeps `native/`, `opentui/`, `verification/`, `.claude/` and `.github/` out of the GitHub archive the installers download: users get only the terminal app. CI fails if the archive ships an experimental front end.
- `installers/`: double-click wrappers for people who don't use a terminal (`Install Sports CLI.command` for macOS Finder, `Install Sports CLI.bat` for Windows, CRLF). Each runs the one-command installer from `main`, then opens the app; the `Uninstall Sports CLI` pair runs the installed uninstaller. They are unsigned, so README explains the first-run Gatekeeper and SmartScreen prompts. `installers/publish.sh` uploads them to the `installers` GitHub release that README links to; rerun it after changing them. The installers also add a launcher: `~/Applications/Sports CLI.app` (an AppleScript applet that opens the `sports` launcher with Terminal, so no automation permission), a Linux `.desktop` entry, or a Start menu shortcut.
- Windows differences live at the boundary: `ad_mute.ipc_path` and `ad_mute.Connection` (named pipe instead of a Unix socket), `ai_ad_mute.venv_python` (`Scripts\python.exe`) and its `py` launcher search, and `save_config` (no POSIX modes). Keep new mpv IPC on `ad_mute.connect`.
- `sports-cli`: the only user-facing executable; `sportscli/app.py`: schedules, sources, screens, asynchronous discovery, player launch and configuration.
- `sportscli/web.py`: `--web`, a phone page served from this computer (live games and TV, ranked by the same checks). It reuses `App.resolve_feed` and `merge_backup` headlessly, and plays every stream through a token-prefixed proxy (`/<token>/p/`) that adds the source's headers and rewrites playlist links, since browsers cannot send `Referer`. Every path requires the token in `web_token`; never log or commit it. iPhone Safari plays HLS natively; other browsers use hls.js. Password mode admits requests only through `Handler.dispatch`. `password_routes` declares each path `public` or `session`; the gate applies transport, POST origin, and the session before the route runs. `tests/test_password_gate.py` requests every route and method.
- `sportscli/remote.py`: a headless `App` (no curses; prompts, mpv and the media URL become events) plus `view`, which describes the current screen as rows, selection and footer actions, and `Remote`, which polls it between keys. `web.py` serves it as `api/app/view`, `api/app/key` and `api/app/exit`. Navigation stays in `App.handle_key`, so `screens.py` is the one statechart; `tests/test_remote.py` compares it with the terminal app key by key.
- `opentui/`: the OpenTUI front end in TypeScript on Bun, with the same screens and keys as the terminal app. It starts `sports-cli --web` (port 8765 when free, so the phone link in its header and `p` QR code stays the same), sends keys to `api/app/key`, draws `api/app/view`, and starts mpv itself when the app asks, reading its stats over the IPC socket. All discovery, checks, backups and the stream proxy stay in Python.
- `native/`: the Rune front end in Rust, a Mac window with the same screens and keys, driven the same way as `opentui/`. It plays the chosen stream inside the window (`native/src/video.rs`: AVPlayer frames into a Rune `NativeSurface`). `docs/native-ui.md` is its design; `verification/native` models its sync with Python, checked by the `verify-native-client` skill; `native/verify.sh` proves in-window video headless.
- `sportscli/smart_search.py`: local query parsing, team suggestions, and result ranking. `sportscli/data/teams.json` is the bundled ESPN team-name index; refresh it with `python3 -m sportscli.tools.update_teams` when appropriate.
- `sportscli/screens.py`: the screen statechart. `App.handle_key` implements it and `tests/test_screens.py` explores every screen state with every key against it; update the chart and `docs/screens.md` with any navigation change.
- `verification/relay/`: TLA+ models of the backup-source failover (`RelayFailover.tla`) and of how a stream with several backups starts (`BackupChoice.tla`), with `check.sh`; the project skill `verify-relay-failover` says when and how to run it, and `docs/relay-failover.md` shows the verdicts and charts.
- `sportscli/players.py`: lazy player-name search and bounded roster verification; keep this separate from team search so slow rosters cannot block the UI.
- `sportscli/progress.py`: optional Rich-backed download progress with a standard-library fallback; no model is downloaded by default.
- `sportscli/providers.py`: bounded public-page discovery (NBA Monster, RoxieStreams, SportsBite, whose event pages or API name a plain HLS playlist) and supported embedded player resolution.
- `sportscli/shows.py`: series kept on disk, listed at the top of Live TV as one row per episode. Episodes are release-named media files under `SPORTS_SHOWS_DIR` (default `shows` in the user's data directory), a sidecar `.vtt`/`.srt`/`.ass` matched by `SxxExx` is the subtitle track, and an optional `titles.json` renames the series and its episodes. Nothing is fetched, so a machine without the files keeps its plain channel list. `web.py` serves these files through `/<token>/media/` with byte ranges and hands the page a `<track>` for the subtitle file.
- `sportscli/tv.py`: live TV channel directory from free M3U playlists (iptv-org's US, English and sports lists, doms9, TheAriaTV, and Free-TV's English groups, without its YouTube entries; direct streams with their required headers, on any port of a public host), merged by channel name with news and major networks first and adult channels left out.
- `sportscli/replays.py`: replay catalog listings, search, and per-replay server discovery.
- `sportscli/relay.py`: session-only local HLS relay for tokenized, image-wrapped streams, with pooled keep-alive connections and merged live sessions.
- `sportscli/merge.py`: playlist parsing and the verified output timeline used to fail over between equivalent live sources by segment name, program date, transport-stream timestamp, or live-edge distance.
- `sportscli/grading.py`: on-demand playlist and segment checks, local grades and ranking.
- `sportscli/checks.py`: two-hour on-disk memory of source check results in the user cache directory, keyed by a hash so no URL or token is stored.
- `sportscli/ad_mute.py`: optional mpv muting for complete replay playlists with explicit ad cues.
- `sportscli/ai_ad_mute.py`, `sportscli/ai_ad_worker.py`: separately installed, optional local frame classifier (NBA-only originally; a locally trained model covers its own leagues) and mpv muting control. Model weights and Python packages live outside the checkout.
- `sportscli/breaks.py`: what to show during a detected break: a break-screen OSD overlay (mpv leaves OSD out of the detector's video screenshots) or another live game in a separate, always-on-top corner mpv window resolved ahead of time.
- `sportscli/tools/export_ad_model.py`: optional developer-only export of the upstream MIT-licensed model using TensorFlow 2.16.2 and Keras 3.3.3; no model files are committed.
- `sportscli/tools/train_clip_ad_model.py`: optional developer-only trainer for the current model, pretrained MobileCLIP2-S0 features with an ad head and an `arena` show head, exported as one TFLite file for the existing worker; needs its own torch/open_clip/scikit-learn/litert-torch environment.
- `sportscli/tools/train_ad_model.py`, `sportscli/tools/label_frames.py`: optional developer-only training of a small int8 multi-sport model from labeled local recordings, and frame sampling/tag conversion for labeling. Never commit recordings, frames, tags or weights.
- `sportscli/tools/record_games.py`: optional developer-only unattended recording of chosen live games at 384x216 for training; it resolves sources through `App` without a screen and must clean up with `App.close()`.
- `sportscli/tools/evaluate_ads.py`: offline evaluation against manually labeled local video; see `docs/ad-detector-testing.md` for labels, data splits, and limits.
- `tests/`: offline tests for discovery, search, playback, relay, player state and UI behavior.

Preserve the lazy workflow: global search uses a local team index and fetches at most three relevant leagues after a brief typing debounce. A separate bounded worker looks up matching players and checks at most five rosters per query, with short-lived caching; clearly label unavailable roster checks. It may preview sources for one identified live game and look up replay servers only after a replay and provider are selected. Keep UI work responsive while directories load, retain the user's selection, and discard stale results when navigating away. Live schedules hide games ESPN marks completed; explicitly offline listings and sources that fail during a session are hidden until refresh. Replay archives intentionally include finished games.

Ad mute requires an explicit choice, a run flag or the Ad mute setting in Settings (saved, off by default): `--ad-mute` uses cues from marked replays, `--ai-ad-observe` previews local NBA predictions without muting, and `--ai-ad-mute` enables experimental muting in mpv for the leagues the installed model lists (NBA only with the original model). Model installation must occur only when `--install-ad-model` is explicitly requested; never commit weights or add the runtime to default setup. Preserve the user's own mute state, delete temporary frames, and do not transmit them. Real-broadcast tests have found false mutes during studio and bench footage; do not claim reliable live-ad detection.

Every sampleable source (up to 80 per screen) receives a background playlist and segment check, six at a time, which also measures download speed against the stream's bitrate (`grading.inspect_stream` `speed`; `app.smoothness`). Sources whose quick check fails are hidden behind `v`; on a live NBA game none of 59 failures recovered when rechecked alone, so these are not transient. The list still keeps at least `MIN_VISIBLE_SOURCES` (five): failed sources fill it up at the bottom, since something is better than nothing. Quick checks do not persist grades; explicit tests and playback failures still hide a source until refresh. Order working sources by smoothness, then measured resolution. Schedule loads, manual checks, and stream resolution run in bounded background workers. Ignore stale results after navigation or refresh, preserve the user's current source when ranking changes, and start players or terminal prompts only on the UI thread.

Live playback adds a backup source unless the user turned it off with `b`. The relay lists only segments it has already downloaded; keep failover inside the relay, never mix home and away feeds, and fall back to direct playback when no backup resolves or a playlist uses `EXT-X-BYTERANGE`, SAMPLE-AES, or separate audio renditions. `sportscli/__init__.py` points Python at the system certificate bundle when a Python.org build has none.

Provider URLs and playlist tokens can expire. Resolve them at selection time, do not check them into the repository, and do not save them in source-check history. Preserve required HTTP headers and keep the local relay alive while a graphical player is using it. Providers can return unsupported players or change without notice; handle failures in the UI and avoid claiming every listing works.

`README.md` is the user-facing setup and controls guide. Update it when changing keys, player choices, sources, or dependencies. Keep local settings in the existing owner-only config file and avoid committing credentials, cookies, local configuration, or captured stream URLs.

## Enforced rules

| Mistake | What makes the next attempt fail |
| --- | --- |
| A password-mode phone-page request skips the transport, origin, or session check | `Handler.dispatch` is the only HTTP entry. `password_routes` declares each path `public` or `session`. `tests/test_password_gate.py` requests every route and method without https forwarding, and session routes without a session. |
