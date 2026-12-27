# Sports CLI

Find a game or replay in your terminal, choose a source, and play it in mpv, IINA, or Celluloid — or watch directly in your browser at [sports.apps.grok.bot](https://sports.apps.grok.bot). Search suggestions appear as you type; the app loads only the relevant schedules and replay catalogs, then finds streams for the game you select. Its compact browsing flow takes inspiration from [ani-cli](https://github.com/pystardust/ani-cli).

Live schedules cover NBA, WNBA, NFL, NCAA football, men's and women's NCAA basketball, MLB, NHL, and soccer: MLS, Premier League, La Liga, Bundesliga, Serie A, Ligue 1, Liga MX, and UEFA Champions League. Search includes replays from supported archives.

## Install

### Double-click install

No typing needed:

- **Mac:** download [Sports-CLI-Mac.zip](https://github.com/osiddiki/sports-cli/releases/download/installers/Sports-CLI-Mac.zip), open it, and double-click **Install Sports CLI**. The first time, macOS says it can't verify the file, because it isn't from the App Store. Click **Done**, open **System Settings → Privacy & Security**, scroll down, click **Open Anyway** next to "Install Sports CLI", then confirm.
- **Windows:** download [Install-Sports-CLI.bat](https://github.com/osiddiki/sports-cli/releases/download/installers/Install-Sports-CLI.bat) and double-click it. If Windows shows "Windows protected your PC", click **More info**, then **Run anyway**.

A window opens, lists what it will install, and waits for you to press Enter. It may ask for your computer's password; nothing appears while you type it, which is normal. When it finishes, Sports CLI opens. From then on, open **Sports CLI** from Applications, Launchpad or Spotlight on a Mac, or from the Start menu on Windows. Double-clicking the installer again updates it.

### Stuck? Let an AI assistant walk you through it

If the installer stops, it copies a message that describes the problem and your computer type. Open [chatgpt.com](https://chatgpt.com), [claude.ai](https://claude.ai) or [gemini.google.com](https://gemini.google.com) (each has a free tier), paste the message, and follow the steps it gives you. The same message is saved as `sports-cli-help.txt` in your home folder.

If you are stuck before the installer even starts, paste this instead:

> I want to install Sports CLI from https://github.com/osiddiki/sports-cli on my computer. I am not technical. Read its README, then tell me exactly what to click and type, one step at a time, and wait for me to say what happened before the next step. Never ask for my password.

### Remove it

- **Mac:** download [Uninstall-Sports-CLI-Mac.zip](https://github.com/osiddiki/sports-cli/releases/download/installers/Uninstall-Sports-CLI-Mac.zip), open it, and double-click **Uninstall Sports CLI**. macOS asks you to allow it the same way as the installer.
- **Windows:** download [Uninstall-Sports-CLI.bat](https://github.com/osiddiki/sports-cli/releases/download/installers/Uninstall-Sports-CLI.bat) and double-click it.
- **Or**, in a terminal, type `sports --uninstall`.

It lists what it will remove (the app, its launcher, its settings and the optional ad detector) and waits for Enter. mpv and Python stay, since other apps may use them.

### Install with one command

On a **Mac or Linux** computer, open **Terminal**, paste this line, and press Enter:

```sh
curl -fsSL https://raw.githubusercontent.com/osiddiki/sports-cli/main/install.sh | sh
```

On **Windows** 10 or 11, open **PowerShell** from the Start menu, paste this line, and press Enter:

```powershell
irm https://raw.githubusercontent.com/osiddiki/sports-cli/main/install.ps1 | iex
```

Then open **Sports CLI** from Applications (Mac), your app menu (Linux) or the Start menu (Windows), or open a new terminal window and type `sports`. On Ubuntu, if Terminal says `curl: command not found`, run `sudo apt install curl` first. On Windows, [Windows Terminal](https://aka.ms/terminal) shows the app best; it comes with Windows 11.

**Prefer not to use a terminal?** Ask an AI coding assistant that can run commands on your computer (Claude Code, Codex, Cursor and others) to *"install Sports CLI from github.com/osiddiki/sports-cli and open it for me"*. The repository's `AGENTS.md` tells it how: it explains what it will install, asks before installing, leaves any password for you to type, and opens the app in a window for you.

The installer lists what it will add and waits for Enter before changing anything. It installs only what is missing:

- **mpv**, the video player.
- **Python** 3.9 or newer, if the computer has none.
- **Homebrew**, the standard Mac package installer, on a Mac without it. It asks for your Mac password.
- On Linux, mpv and Python come from your package manager, so it may ask for your password.
- On Windows, Python and mpv come from winget, the package installer built into Windows. Without winget, install "App Installer" from the Microsoft Store first.

On a Mac or Linux the app goes in `~/.local/share/sports-cli` and the `sports` command in `~/.local/bin`; on Windows both go in `%LOCALAPPDATA%\sports-cli`. The installer adds the command's folder to your `PATH` if needed. It never installs Node.js or the ad detector unless you ask for them.

| Command | Does |
| --- | --- |
| `sports` | Start the app |
| `sports --update` | Download the latest version; your settings stay |
| `sports --uninstall` | Remove Sports CLI and its settings; asks first |
| `sports --setup` | Install anything missing again, such as mpv |
| `sports --setup-ppv` | Add PPV sources: installs Node.js and the PPV resolver |
| `sports --setup-ads` | Add the local ad detector, including a Python it supports |

If something is missing while you use the app, the status line names the command that fixes it.

### Manual setup

For development, or to choose each piece yourself, you need Python 3.9+ with `curses`, Git, and a player. Node.js 20+ and npm are needed only for the optional PPV resolver.

**macOS:** `brew install mpv node`, and optionally `brew install --cask iina` for [IINA](https://iina.io/), a native graphical player.

**Ubuntu / Debian:** `sudo apt install git python3 mpv nodejs npm`. Check `node --version`; if it is below 20, install a newer version from [Node.js](https://nodejs.org/). For a graphical player, optionally install [Celluloid](https://celluloid-player.github.io/) with `sudo apt install celluloid`. Other Linux distributions can use their own package manager.

**Then:**

```sh
git clone https://github.com/osiddiki/sports-cli.git
cd sports-cli
./setup.sh
./sports-cli
```

The setup script installs a pinned copy of the [PPV HLS resolver](https://github.com/Lunatic16/ppv-hls-proxy) in `resolver/` when Node.js 20+ is available, and, when pip is available, [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz) for faster typo matching and [Rich](https://github.com/Textualize/rich) for download progress in `.deps/`. You can run `./sports-cli` without setup; built-in search and progress displays still work, and PPV sources need the resolver. To update a checkout later, run `git pull` and then `./sports-cli`; rerun `./setup.sh` to install or update the optional packages.

## First run

1. The app opens on Home. At the top is a menu: Tonight, By sport, Replays, Live TV, Search and Settings. Below it are tonight's NBA, NFL, NHL, MLB, Premier League and MLS games, live ones first with a red light. Press `Enter` on a game to see its sources, `↑` to reach the menu and `←` `→` to choose in it (the title and status line say what each tab holds), `s` to pick one sport's schedule, or `/` to search across everything. Use `./sports-cli --search` to open directly into search.
2. Try `stephen curry`, `warriors`, `mavs rockets`, `lakers vs blazers oct 27`, or `tamu vs alabama`. Select a player to see their team's games and replays. Team results are grouped with live broadcasts, up to ten recent replays, and upcoming games. Matching team suggestions follow below. The app checks a relevant team's upcoming schedule and, for specific NBA matchups, searches a few older replay pages in the background.
3. Use the arrow keys and `Enter` to open a game, a home or away broadcast list, or a replay. Home and away choices appear when a directory identifies those sides; open the live game to see all sources, including unlabeled ones. Replay listings for the same game are grouped; choose a provider, then a server. In search, `Ctrl-U` clears the query, `Ctrl-R` refreshes, and `Esc` goes back.
4. Select a stream and press `Enter` to play. Resolution runs in the background while you browse; going back or choosing another stream cancels the pending launch. The stream list shows its provider, broadcast side, listed or measured quality, and availability check. Press `o` to filter by provider, `a` by home or away broadcast, or `f` to filter sources by name. Press `x` to test a source, `v` to show sources that failed their checks, and `r` to refresh.
5. On macOS, switch between mpv and IINA in Settings (`,`); on Linux, between mpv and Celluloid. The graphical player must be installed first.
6. To browse archives, choose Replays in Home's menu (or press `3`) and pick a sport. Press `s` in a game, replay or stream list to choose a different sport.

Press `?` for the in-app controls and `Ctrl-F` to return to global search from another screen. `Esc` goes back. `Ctrl-X` quits from search; `q` quits from the other lists. The schedule date is in Eastern time; game times are displayed in your machine's local timezone. Completed games are omitted from live schedules but may appear as replays.

Search uses a small bundled team index and local fuzzy matching; it does not download or run an AI model. RapidFuzz accelerates typo matching when installed; the standard-library fallback works without it. For player names of at least three characters, the app also searches ESPN in the background and checks a small number of matching team rosters. Suggestions appear while checks continue and are marked **roster unverified** until confirmed; the label remains if a roster cannot be checked. Selecting a player opens their listed team's results; a replay is a team game and does not guarantee the player appeared in it. Player lookup needs an internet connection and depends on ESPN's coverage and roster data.

Schedule searches query at most three relevant leagues. The app fetches broadcast listings only for an identified live game and looks up replay servers only after selection. Results depend on what schedules and archives provide.

When using mpv, close its window or press `q` in mpv to return to the picker. IINA and Celluloid open separate windows, leaving the picker usable. **Keep the terminal app open while playing a local relay stream.**

## Watch on your phone

You can use the hosted web page directly at [sports.apps.grok.bot](https://sports.apps.grok.bot) with no install, or run your own copy from this computer. The hosted page has no password, keeps no viewer accounts, and plays through its own server; backup merging and Play on TV through the computer need your own copy.

Turn on **Watch on your phone** in Settings (`,`), or run `sports --web` (or `./sports-cli --web`) without the app. Either serves a page from this computer: live games with their checked and ranked sources, and Live TV channels. Video plays in the browser. The computer does the source finding, checks, backup sources and headers, so it must stay on and keep the app (or the command) running. The same page works on a phone, a computer, or a TV. A wide window uses two columns and larger type. Arrow keys move between controls. Escape, the remote Back key, or the on-screen back button returns to the previous list.

1. Choose **Watch on your phone** in Settings, which shows the link and a message about it, or run `sports --web`, which prints one or more links, such as `http://your-mac.tailnet.ts.net:8765/abc123/`.
2. Open a link on your phone. On the same Wi-Fi, any of them works. Away from home, install [Tailscale](https://tailscale.com) on both devices and use the `ts.net` or `100.x` link.
3. On an iPhone, tap Share, then **Add to Home Screen**, to open it like an app.

**Watch now.** Open a game and tap **Watch now**: the computer picks the best working source, moves past any that will not open, and keeps backups ready. Choose Home or Away first to stay with that broadcast. If your connection cannot keep up, it changes to a lighter picture before it stalls; through a password page's tunnel it starts at 720p or less. Sources that pass their check appear below as they are found, and stay in place: **Best first** sorts them when you ask, and **Show more** lists the ones that failed or were not needed. Checking stops once there are plenty of good ones.

**Play on a TV in the house.** While something plays on the page, **Play on TV** lists the Apple TVs and other AirPlay screens on the home network. Pick one and the computer tells that screen to play the stream, fetching it straight from the computer over your Wi-Fi: your phone, the internet and screen mirroring are not involved, so you can lock the phone. The first time, the TV shows a four-digit code to type on the page. This needs the optional `pyatv` package (`pip install pyatv "srptools<1.0"`) on the computer, and with a page password the computer must accept connections on the port after the page's (8766 by default, `SPORTS_WEB_TV_PORT`); that port serves only the random per-stream TV links, never the page.

The random part of the link is its password. It stays the same between runs, so bookmarks keep working, and it's stored in your config file as `web_token`; delete that line to get a new link. Anyone with the link who can reach your computer can watch through it, so share it only with people you trust. Use `--web-port` to pick another port. Replays, search and the ad detector are terminal-only for now.

## Native window (Mac, experimental)

The terminal app is Sports CLI. This window is an experiment: the installers leave it out, so it needs a Git checkout and Rust. `native/` runs the same app as a Mac window drawn with Rune, and plays the game inside the window. Each league has its own accent colour, and the selection glides between rows. Every source shows a signal ruler: lit ticks for how well it plays, tall ticks for sharpness. Building it needs [Rust](https://rustup.rs):

```sh
cd native && cargo run --release
```

The keys are the terminal app's. On the player, Space pauses, `m` mutes, Esc or Tab shrinks the video into a corner so you can keep browsing, Tab brings it back, `o` opens the stream in mpv instead, and Backspace or ⌘. stops it. A finished replay adds a timeline: Left and Right jump 10 seconds, Shift with Left or Right jumps a minute, `[` and `]` jump to the previous or next period, and you can drag the bar. The bar shows the period and how far in you are. It does not show the score. In mpv, the seek keys stay as mpv defines them, and `[` and `]` jump the same periods when the replay has them. Ad muting and the stats overlay need mpv, so press `o` for those. [docs/native-ui.md](docs/native-ui.md) explains the design.

## Controls

The app opens on **Home**: a menu of Tonight, By sport, Replays, Live TV, Search and Settings at the top, then tonight's games across leagues, each marked with its league. Every footer shows its keys in bold, and a list that continues below the window ends in `↓ N more below`. Every key means the same thing on every screen, and each screen's footer lists the keys that work there.

| Key | Action |
| --- | --- |
| `1` to `9` | Open that row of the list, counted from the top; the numbers are not drawn |
| `↑` from the first game, `←` `→` | On Home, reach the menu and choose in it; `1` to `6` open Tonight, By sport, Replays, Live TV, Search, Settings |
| `Tab` | On Home, jump between the menu and the games |
| `/` | Search teams, players, games, replays and TV channels |
| `,` | Open or close Settings: player, cache, terminal video, backup source, phone page, ad mute, ad breaks, add-on, PPV resolver |
| `↑` `↓` (or `j` `k`) | Move |
| `Enter`, `→` or `l` | Open or play |
| `Esc`, `←`, `h` or `Backspace` | Back up one level; repeated, it reaches Home |
| `s` | Change sport, on a schedule, a replay list or their sources; on Home, open one sport's schedule |
| `f` | Filter the current list (games, replays, channels, sources) |
| `r` | Refresh the current list |
| `[` `]` | Previous or next day on a schedule |
| `x`, `i` | On sources: test the selected source, or show its media URL |
| `o`, `a`, `g` | On sources: cycle provider, home or away feed (live games), rank by your checks |
| `u` | On sources: play a pasted media URL |
| `?`, `q` | Help or quit |

A key that does nothing on the current screen says so on the status line. In search, letters type into the query: `Esc` goes back, `Ctrl-U` clears and `Ctrl-X` quits. While a stream plays, keys go to mpv (Space pause, `m` mute, `q` back to the app).

`./sports-cli --tv` starts on live TV, `./sports-cli --league ncaaf` opens college football directly, and `./sports-cli --league nba --date 2026-10-31` picks a schedule date. `./sports-cli --list --league wnba` prints a plain-text schedule and the first game's streams; `./sports-cli --list --tv` prints the main channels. Run `./sports-cli --help` for all league codes.

**When playback goes wrong.** Sports CLI keeps a record of each play on this computer: which source played, when the backup took over and why, segments a source got wrong or failed to send, how mpv ended and what its log warned about, and from the phone page, what the browser's player saw (start time, stalls, errors, the kind of device). `./sports-cli --report` summarizes the last 24 hours (`--report 72` for three days). The files are in `telemetry` beside the settings file, readable only by you, kept 14 days; stream addresses keep only their host, and nothing is sent anywhere. Set `SPORTS_TELEMETRY=0` to turn it off.

## Sources and options

### Live directories

| Source | Coverage and behavior |
| --- | --- |
| StreamFree | Multiple sports; sources marked not live are omitted and fresh playlist URLs are resolved on selection. |
| PPV | Multiple sports and broadcast labels; uses the local PPV resolver. |
| NTV | Multiple sports and event-specific servers; some channels require the app's local relay. |
| SportsBite | Direct HLS feeds from matching live events. |
| RoxieStreams | Plain HLS playlists for NBA, NHL, MLB, NFL, college football and soccer, found from the site's event pages; the stream check measures the picture. |
| NBA Monster | Additional NBA directory; individual embedded players are resolved when selected. |
| doms9 | Direct feeds from the live-event playlist for NBA games in progress. |
| Pitsport | Per-game 1080p HLS for the NBA, NFL, MLB and major soccer leagues; the playlist is refreshed on selection and its image-wrapped segments play through the local relay. |
| Sports add-on | Optional compatible Stremio manifest configured with `a`; results depend on the add-on. |

Sources are listed as Stream 1, Stream 2 and so on, best first; the number also plays it, and the second line names the site and marks the best working one Recommended. A dash for broadcast side or picture means the directory did not provide it. The PICTURE column shows the measured resolution once a check has run, otherwise the one the directory reported. Labels can be wrong. When two sites list the same link it appears once. Sources that do not report live status may still be unavailable.

While choices load, the app checks every source it can sample in the background, six at a time. It downloads part of a media segment and compares the download speed with the stream's bitrate. `Smooth` means the server delivers video at least twice as fast as it plays, `OK` means fast enough, and `May lag` means it may fall behind. Sources whose check fails, such as a page with no playable stream or an `HTTP 403`, are hidden: `v` shows or hides them. The list never drops below five sources for a failed check; if fewer pass, failed ones fill it up at the bottom, since a check can fail on a source that still plays. On a live game in testing, none of the failed sources worked when checked again alone. The list puts working sources first, smooth ones before ones that may lag, then higher resolutions. PPV sources show `Not tested yet` because they are resolved only when selected. Results appear without waiting for these checks. The app remembers each check for 2 hours, so reopening a game or channel keeps its order without checking again, and `r` on the sources screen checks everything again. A source that failed says why in plain words on its second line.

If resolution, a test, or mpv playback fails, the source is hidden for the current list. Press `r` to fetch the list again. A missing local dependency is reported without hiding the source. Some players use short-lived tokens or wrapped video segments; the session-only relay on `127.0.0.1` refreshes tokens and supplies normal HLS to the player. Its URLs stop working when the app exits.

### Live TV

Choose Live TV in Home's menu (or press `4`), or start with `./sports-cli --tv`. `./sports-cli --list --tv` prints the main channels and their sources. Sports channels (ESPN, ESPN2, FS1, TNT, NFL Network) are listed first, then news and the major networks, followed by about 3,900 other channels, including about 400 sports channels from around the world. On an NFL Sunday an NFL RedZone row also leads the schedule; it plays when a playlist carries the channel. Press `f` to filter by name, or find a channel from `/` search, then Enter to see its sources. They come from free playlists listed by FMHY ([iptv-org](https://github.com/iptv-org/iptv)'s US, English-language and sports lists, [doms9](https://github.com/doms9/iptv), [TheAriaTV](https://github.com/aria-tv/aria), and the English groups of [Free-TV](https://github.com/Free-TV/IPTV), which lists only legal free channels). Opening a channel checks its sources in the background; the PICTURE column then shows the measured resolution, and the smoothest, highest-resolution working source moves to the top. Free US feeds of a network can all be down at once; CNBC then falls back to its English CNBC World, UK and Asia feeds, which the source label names. Some free streams work only from the US. Channels play like games, including the backup source; AI ad detection stays off for TV.

Series kept as files on the computer lead the list, one row per episode, above the channels. Set `SPORTS_SHOWS_DIR` to their folder (by default `shows` under the app's data directory) and name them the way releases are, such as `All.The.Love.Our.Hearts.Carry.S01E01.Attraction.1080p.mp4`. A subtitle file with the same `S01E01` tag (`.vtt`, `.srt` or `.ass`) is shown over the episode, and a `titles.json` in that folder can give the series and episodes their own names. Episodes play in mpv like any other stream, and the phone page streams them to browsers, including TVs, with seeking and subtitles.

### Backup sources

When you play a live game, the app also resolves up to two other sources for the same broadcast side. It favors sources with enough download speed for live playback. Among backups with similar speed, it prefers the sharper picture, and for multi-variant playlists it matches the primary stream's resolution. The local relay on `127.0.0.1` keeps a backup that lines up with your choice when available and downloads each segment before handing it to the player.

If your source freezes, stops listing new segments, fails a segment, or downloads slower than the game plays, the relay can continue from the backup. After the original feed's playlist has advanced reliably for 30 seconds, the relay can switch back on a shared video clock, shared segment names, or program dates once it verifies the next segment downloads at playback speed. If playback had to fall back to a lower-resolution stream, it also probes and returns to the higher-resolution primary once it is steady again. If the relay cannot line up a return to an equal-quality backup, it keeps the backup playing. To try the original feed yourself, choose it again from Streams. In mpv, press `q` to return to Streams first.

If a selected live feed fails to resolve, playback can start from a backup that has resolved in the meantime.

The backup is used only for live HLS sources that are not encrypted or split into separate audio playlists; browser-only sources are not used as backups, and PPV sources are tried after the others because their resolver is slower. Home and away feeds are never mixed, because their commentary differs. If no backup resolves within about 10 seconds, the stream plays directly as before. Turn this off in Settings (`,`); the setting is saved. A backup doubles playlist requests but not video downloads, which come from one source at a time.

### Rewind during playback

Press `←` or `→` in mpv to seek by five seconds. Press `↓` to go back a minute when that much video is available. The player can use 128 MiB for played video and borrow unused space from the forward buffer. How far you can rewind depends on the stream's bitrate and the video available to the player. The **Buffer before playing** setting controls how much video the player tries to read ahead.

In the terminal app, open Settings with `,` and turn on **Live rewind** for compatible live games in mpv. The app keeps up to 15 minutes of video on your computer, capped at 512 MiB. History starts when playback starts. Sports CLI clears the history when you close mpv.

| In mpv with Live rewind on | Action |
| --- | --- |
| `Alt+r` | Play from about 30 seconds behind live, or the oldest saved point if less is available |
| `Alt+Home` | Play from the oldest saved point |
| `Alt+l` | Go back to live |

Live rewind works with supported unencrypted HLS feeds. Sports CLI plays other feeds as usual.

### Replays

The replay view uses Basketball Replays and Basketball Video for basketball, NFL Video for football, FullMatchShows for soccer, and WatchReplay for MLB and NHL. It fetches listings only for the selected league and looks up servers only after you select a replay. Soccer replay listings can include multiple competitions. Search depends on each directory; when a site blocks search, the app filters its recent listings instead. Coverage and playable server support vary, and a full match may be listed as separate parts. More replay indexes are listed by [FMHY](https://fmhy.net/video#sports-replays).

### Source checks and ranking

Press `t` to resolve the selected source and read part of one segment from your connection. The test runs in the background, so you can keep browsing; up to two manual tests can run at once. The app shows video height when it can determine it from the playlist or an optional `ffprobe` installation. This is a point-in-time check, not a sustained playback or buffering test.

The last 20 manual `t` checks are stored per provider, server, or channel; background checks do not affect grades. After at least three tests, A, B, C, and D correspond to success rates of at least 90%, 70%, 50%, and below 50%; fewer tests show `?`. The adjacent count shows the number of successful and total checks. Press `g` to rank sources: those with a recently reachable segment come first, followed by unchecked choices and then explicit HTTP failures. Previous manual results break ties within those groups. Your selection stays on the same source as new checks arrive.

### Ad mute

Choose **Ad mute** in Settings (`,`); the choice is saved for next time. To enable it for one run instead, start with `./sports-cli --ad-mute`, which wins over the saved choice. A fresh install leaves it off. It currently works only in mpv for complete replay HLS playlists with explicit `EXT-X-CUE-OUT` / `EXT-X-CUE-IN` ad markers. The app mutes at marked breaks and restores sound afterward if it was responsible for muting. It does not download a model, send frames to a service, or run AI.

Most live streams tested do not include these markers, and this setting does not yet detect their commercials. A replay without markers, IINA, and Celluloid also play without automatic muting. Manual mute controls remain available in the player.

For an **experimental local AI detector for NBA broadcasts**, install it separately, then opt in from Settings (`,`), or for one run with a flag:

```sh
sports --setup-ads       # one-time optional setup
sports --ai-ad-observe   # show predictions, keep audio unchanged
sports --ai-ad-mute      # enable for this run
```

`sports --setup-ads` installs a Python the conversion tools support when the computer has none (Python 3.12 from Homebrew, your Linux package manager or winget), then runs the detector setup. From a Git checkout, run `./sports-cli --install-ad-model` instead. If setup is interrupted, running it again starts over cleanly.

The install downloads the original 150 MB model and conversion packages, verifies its checksum, and quantizes it locally. The model download shows byte progress; the later install and conversion steps show an activity indicator because their total time is unknown. Allow about 1.5 GB of temporary disk space during installation. It removes the source model and conversion environment afterward, leaving the 22 MB model and an isolated runtime in `${XDG_DATA_HOME:-~/.local/share}/sports-live/ad-mute/` (on Windows, `%USERPROFILE%\.local\share\sports-live\ad-mute`). On Linux and Apple Silicon, the finished installation takes roughly 200 MB, depending on Python and platform. Intel Macs use a larger TensorFlow runtime. Setup needs Python 3.9–3.12 (3.10–3.12 on Windows) with `venv` and pip. If the app runs on a newer Python, it searches for a compatible version. The normal launcher never installs the model automatically, and the Git checkout contains no model weights.

This detector samples video frames locally in mpv and sends nothing to an AI service. The original model was trained for NBA video only. A locally trained model replaces it, and that model is disabled for leagues it was not trained on. The developer guide's current model also mutes in-arena shows during breaks: dance teams, fan contests, fan cams and mascot acts. Crowd shots and the anthem keep their sound. Try `--ai-ad-observe` first: it shows predictions without muting. In tests with real NBA broadcasts and commercials, the detector also classified some studio and bench coverage as ads. Automatic muting is experimental and may silence game coverage; use mpv's `m` key to override it; unmuting also ends the break screen and corner preview until coverage returns. The model is a quantized version of the MIT-licensed [NBA-redzone-ML model](https://huggingface.co/plt3/NBA-redzone-ML), and the project describes its original training and evaluation [here](https://github.com/plt3/NBA-redzone-ML).

Choose what happens during a detected break in Settings (`,`). **Mute only** is the default. **Break screen** also covers the picture with the matchup until coverage returns; the detector keeps watching the game underneath. **Other game in a corner** adds a small, always-on-top mpv window with another live game from the same schedule, with its sound on, and closes it when your game returns. The other game's stream is found in the background when playback starts, so the first break may begin before it is ready. If no other game is live, you get the break screen only. Press `q` in the corner window to close it for that break.

To collect footage for your own detector, start with `./sports-cli --record ~/ad-data/recordings`; mpv saves each stream you play there, including commercials. Recordings stay on your machine and must never be committed. For developers comparing detectors against labeled local recordings, or training a small multi-sport model, see [ad detector testing](docs/ad-detector-testing.md). An installed trained model enables AI detection for the leagues it was trained on.

### Add-ons and resolver

Set a compatible sports Stremio add-on in Settings (`,`). For example, [Sports Streams](https://sports.highfly.to/configure) offers a manifest after its one-time setup. The app queries the selected sport and generic sports catalogs for direct URLs. Pass a manifest for one run with `./sports-cli --addon 'https://…/manifest.json'`.

The PPV helper runs only when needed on `127.0.0.1:38765` and is closed on exit if the app started it. To use a different checkout, set it in Settings (`,`) or pass `--resolver-dir /path/to/ppv-hls-proxy`; run `npm install` in that checkout first. Settings are saved with owner-only permissions in `${XDG_CONFIG_HOME:-~/.config}/nba-tui/config.json`. Source-check history does not store media URLs or tokens. The app does not decrypt DRM-protected streams.

Streams and archives change frequently. Try another source or increase the cache with `c` if playback stalls. For development and agent setup, see [AGENTS.md](AGENTS.md).
