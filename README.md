# Audio Atlas

![Audio Atlas: 3D Earth Atlas & Unified Wayland Overlay Widget Player](preview.png)

**World Radio, Colorful Widget Player Skins, Mixed Audio Playlists, Spotify & Apple Podcasts, Ask AI Curation, Programme Guides & On-Demand Search on an interactive 3D Earth Atlas** — formerly *Earth Radio Map*, companion Omarchy shell plugin to **Maprisma Audio Atlas** (pure Python + QML for effortless Omarchy plugin installation).

Explore thousands of live internet radio stations across the planet on both an **animated 3D Earth Atlas** and **interactive OpenStreetMap continent tabs** with smooth scroll-zooming, country borders, switchable map skins, 205 station programme guides, background scheduled starts, and on-demand podcast & topic search.

## Features

- **Planned Topics in Radio & Podcasts + Ask AI (`v1.3.0`)**:
  - **On-demand / Planned Mode in Topic Search (`Ctrl+3`)**: Switch Topic Search to **Planned** and submit a search (Enter or Search button) to query upcoming radio broadcasts (up to 7 days ahead from programme guides, with **Schedule**) alongside **Podcasts (where available)** from your subscribed feeds and up to 6 iTunes-matched feeds via Podcasting 2.0 `<podcast:liveItem>`, future `<pubDate>` schedules, and recent `<itunes:episodeType>trailer</itunes:episodeType>` previews.
  - **Ask AI Integration**: Ask AI can emit clickable **Planned** topic search chips (`planned: true`), and **Programme & schedule** checks your subscribed podcast feeds locally when podcasts are mentioned (never forwarding AI questions to iTunes Search).
- **Unified Wayland Layer-Shell Widget Player, Bar Right-Click Menu & Transport Bar Redesign (`v1.2.0`)**:
  - **Unified Bar-Anchored Layer-Shell Overlay (`earth_radio_app.py`, `ui/app.py`, `BarWidget.qml`)**: The former separate Mini-player and Widget Player have been merged into a single **Widget Player** running as a native `Gtk4LayerShell` overlay (`Layer.OVERLAY`, `KeyboardMode.ON_DEMAND`, namespace `earth-radio-map`) anchored directly to the clicked bar icon on the active monitor — floating cleanly like WLAN Monitor instead of tiling as a normal window, with click-outside dismissal, exact `_FixedOverlayCard` sizing, adaptive corner resize grip (double-click resets to `380×520`), 10 animated skins, 3 adaptive tiers (Strip / Card / Drawer), and unified dialog yielding so modal dialogs never open behind the overlay. Legacy `--view small` / `start_small_view` settings map seamlessly to Widget Player; Full view (`--full`) stays a normal window.
  - **Bar Icon Right-Click Menu (`BarWidget.qml`, `I18n.js`)**: Right-clicking the Omarchy bar icon opens a native `PopupCard` context menu in all 8 languages with live Now Playing status, **Play / Pause**, **Stop**, next scheduled start + **Schedule…**, **Widget Player**, **Open Full App**, **Settings…**, and **Quit**.
  - **Redesigned Bottom Transport Bar (`ui/now_playing_bar.py`, `ui/widget_player_view.py`)**: Dedicated transport pill (`Previous · Play/Pause · Next · Stop`) with crisp GTK4 symbolic skip icons (`media-skip-backward-symbolic` / `media-skip-forward-symbolic`) distinct from `■` Stop, prominent accented Play/Pause button, separated secondary actions (`☆ · ≡ · ⋯`), responsive two-row narrow layout, and split centered transport row + full-width volume row in Widget Player.
- **Visual Playlist Builder, Full Playlist Controls & Remote Playback Guide (`v1.0.0`)**:
  - **Interactive Playlist Builder & Preview (`ui/playlist_builder_dialog.py`)**: Build or extend mixed playlists visually with zero outbound requests on open — add artist, title, genre, keyword, or podcast criteria, click **Search & Preview** or **Search more** (preserving existing selections) across RSS podcasts, Spotify tracks/episodes, and the public iTunes/Apple Music catalog, toggle candidates, and save atomically with compare-and-undo.
  - **Expanded Playlist Management**: Duplicate, clear, multi-select remove with confirmation, move up/down, and deterministic sorting (`Podcasts first`, `Streaming first`, `Shortest`/`Longest`, `Title A–Z`, `Artist A–Z`), all backed by revision-checked compare-and-undo tokens (`radio/playlists.py`).
  - **Remote Playback & Streaming Polish**: Step-by-step Remote Playback Guide explaining how browsers and desktop players (Cider, Spotify Desktop App) sync back via MPRIS, improved metadata URL & artwork CDN provider detection (`radio/streaming.py`), and explicit Spotify Queue / Settings guidance.
- **Colorful Widget Player, Mixed Playlists, Spotify/Apple Podcasts & Ask AI (`v0.10.0`)**:
  - **Colorful Animated Widget Player & Separate Look**: 10 animated Cairo backgrounds (`Pop Bubbles`, `Synthwave Grid`, `Aurora`, `Mesh`, `CRT Wave`, `Rain`, `Vinyl Waves`, `Starfield Warp`, `Prism Bars`, `None`), 7 vivid palettes (`Rainbow Pop`, `Neon Pop`, `Sunset`, `Ocean`, `Cotton Candy`, `Cyber Lime`, `Theme`), plus independent **Player skin** and **Player corners** (`Follow`, `Pill` 22px, `Rounded`, `Slight`, `Square`) settings that stay strictly reduced-motion safe.
  - **Unified Mixed Audio Playlists**: Private `0600` atomic `playlists.json` store combining RSS podcast episodes, Spotify tracks/episodes, Apple Music, and Amazon Music links with reordering, sorting, auto-advance on local EOF, cross-provider deduplication (`streaming:<provider>:<kind>:<id>`), **Send to Spotify Queue**, and a **Playlists** filter chip right inside Widget Player.
  - **Spotify Podcast Episodes & Queue**: Added `user-read-playback-position` scope, saved episodes, expandable show episodes, `additional_types=track,episode` now-playing parsing, and `+Q` / `+PL` buttons.
  - **Apple Podcasts (Zero-Login RSS)**: Resolve public `podcasts.apple.com` show or episode links into validated HTTPS RSS feeds via iTunes Lookup (auto-subscribes and shows the resolved podcast directly, with a web fallback when no public RSS feed exists).
  - **Ask AI › Playlists**: Strict opt-in privacy consent (`include_private_playlists`), URL-free validated actions (`create`, `rename`, `delete`, `add_items`, `remove_items`, `reorder`), deterministic local labels, exact-title matching, 1-click Apply/Undo, and an **Ask AI** shortcut inside the Playlists panel.
- **Compact Widget Player (`v0.9.0`)**: Sleek single-column day-to-day player reachable from the navigation rail (**Widget player**), CLI flags (`--widget`, `--full`, `--view widget|small|full`), or **Settings › Window & Interface → Default view** (`Full app` / `Widget player` / `Small view`). Dynamically lowers the minimum window size (`300×110`) while active.
  - **Now Playing hero card**: pulsing live status dot, animated 4-bar equalizer, smooth title and Play/Pause/Spinner crossfades, scroll-wheel volume (`±5%`, unmuting when scrolling up), drag-safe podcast seek bar, Stop enabled while paused, sleep timer chip (click to cancel), click-to-copy track title, and station/podcast favorite toggle. Respects `gtk-enable-animations` and pauses all tick callbacks when idle, paused, unrealized, or hidden.
  - **Inline schedule indication**: header alarm pill (`HH:MM`, paused, or timer-unavailable indicator), next-schedule strip with countdown and `+N` badge, collapsible inline drawer (enable/disable switches, **Pause all / Resume**, **Add**, **Manage**), and per-station upcoming schedule badges on station rows.
  - **Podcast favorites, resume & inline episodes**: **Continue listening** section with progress bars and remaining time, favorite & subscribed shows persisted privately in `$XDG_CONFIG_HOME/omarchy/earth-radio-map/podcasts.json` (mode `0600`, atomic writes — `favorites.json` stays unchanged), active show highlight & equalizer, loading spinner, dismissible feed error banner, and expandable inline RSS episode drawers with **Up Next** queue toggle. All podcast requests go through `radio.net.fetch` (HTTPS-only, pinned public IPs, 2 MiB cap), XML feeds block `<!DOCTYPE`/`<!ENTITY>` via `parse_safe_xml`, remote cover images are never fetched, and all GTK labels use plain text (`set_use_markup(False)`).
  - **Unified search & shortcuts**: one search bar across favorites, directory stations, and podcasts with `All | Stations | Podcasts` filter chips. Supports `Ctrl+F` / `/`, two-step `Esc` (unfocus → clear search → hide), `Space` (favorites-first play/pause), `Left`/`Right` (seek `-15s`/`+30s` or step station), `Up`/`Down` (volume `±5%`), `M` (mute), and `1`–`9` (quick-play slots). Closing **Settings** or **Schedule** opened from Widget Player returns directly to Widget Player.
- **Responsive Navigation Rail & Workspace Shell (`v0.8.0`)**: Clean left sidebar switching between **Explore** (`Ctrl+1`), **Library** (`Ctrl+2`), **Topics** (`Ctrl+3`), **Schedule** (`Ctrl+4`), and **Ask AI** (`Ctrl+0`, when enabled), with bottom links for **Widget player**, **Mini-player**, **Shortcuts (`?`)**, **Settings**, and **Hide window**. Automatically collapses to an icon-only rail on narrow windows (`<960px`).
- **Explore Radio (`Ctrl+1`) — 3D Globe, 2D Map & List Modes**:
  - Contextual Explore toolbar with a **3D Globe / 2D Map / List** switcher, **Region** dropdown (**World, Europe, North America, South America, Asia, Africa, Oceania**, wrapping cleanly across ±180°), global **Search**, **Surprise me**, **Station Drawer** toggle, and a **Map options** popover (skin, borders, auto-rotate, live Day/Night terminator). Genre filter chips appear only inside Explore.
  - **Non-Interrupting Beacon Preview Card**: Clicking a station beacon opens a floating preview card (plain-text labels, **Play**, **Favorite**, station menu, **Close**) without cutting off what you're listening to. Click the same beacon again or press **Play** to tune in.
- **Animated 3D Earth Atlas**: Interactive orthographic 3D globe with real-time UTC **Day/Night solar terminator** & twilight glow, atmospheric rim glow, drag momentum inertia, idle auto-rotation, smooth cubic ease-out fly-to animation, spatial station clusters, and pulsing active broadcast beacons.
- **Interactive OpenStreetMap World & Continent Maps**: Dedicated presets for **World**, **Europe**, **North America**, **South America**, **Asia**, **Africa**, and **Oceania** on a GPU-accelerated GTK 4 slippy-tile engine.
- **Switchable Map Skins**: Switch instantly between **Dark**, **Light** (Esri dark/light gray canvas with labels), **Standard OSM**, **Satellite**, **Hybrid** (Satellite + labels), and **Terrain**. No API key needed. Skins also adapt the 3D Atlas palette. On HiDPI screens satellite imagery loads one zoom level deeper for sharp pictures.
- **Country Borders Overlay**: Crisp vector country borders from Natural Earth (public domain) rendered over every map skin with a **Borders** toggle inside **Map options** (or `B`).
- **Modular Topic Search (`Ctrl+3`) & Dedicated Up Next Queue**:
  - Search national & international public radio stories and podcasts by topic across **ARD Audiothek** (GraphQL), curated official RSS feeds (**Deutschlandfunk, Dlf Kultur, Dlf Nova, ORF Ö1, SRF, BBC World Service, NPR, Radio France, CBC**), and **iTunes Podcast Search** — zero API keys required.
  - Filter by **Language** (`All`, `DE`, `EN`, `FR`), **Broadcaster**, and **Sort** (`Relevance` / `Newest`), with 10-minute query cache, 15-minute RSS feed cache, partial-error / geo-block banners, and quick-topic suggestion chips.
  - **On-Demand Seek Bar** (`−15s` / `+15s`, scrubbable timeline, `mm:ss / mm:ss`, `● ON DEMAND` badge) that automatically appears for on-demand episodes and hides for live radio.
  - **Dedicated `Up Next` Queue Panel**: Open from the count-badged queue button in the bottom player bar (available on every workspace). Supports **Play**, **↑ / ↓** reordering, **Remove**, **Clear** with a 7-second **Undo** bar, and automatic advance at episode end. Prev/Next buttons step cleanly within Up Next when playing on-demand audio without jumping to live radio.
- **Scheduled starts (`Schedule`, `Ctrl+4`)**:
  - One station menu everywhere (Favorites, Recent, station list and search results; the `⋯` button or a right-click): **Play**, **Programme…**, **Schedule start…**, **Show on map**, **Open website**, **Copy stream URL**, **Add to / Remove from favorites**, and for favorites **Move up / down**, **Rename…** and **Set group…**.
  - **Schedule start…** opens an editor: station (prefilled, or picked from favorites, recent and the whole directory), **Once / Daily / Weekdays / Weekends / Weekly** (day chips), date and time, **Stop after** (15 min … 3 h or a custom 1–720 min, with the 10-second fade of the sleep timer) and an optional label, with a live “Starts Wed 3 Dec, 07:00 — in 18 h 25 min” line and a warning when another start falls into the same minute.
  - The **Schedule** page (also `earth-radio-map-toggle --page schedule`) lists every start under Today / Tomorrow / Later / Off & past with repeat and stop badges, an on/off switch, Edit and Delete (with Undo), plus **Pause all**.
  - Starts also work while the window is closed or the app is not running: a systemd user timer starts the app hidden at the time (see *Maintainer notes*). A sleeping PC is not woken. A start up to 10 minutes late still plays (longer while a planned stop or programme is still ahead), otherwise it is marked **Missed** with one desktop notification; a stream that fails after resume is retried three times (5 s apart). When the app was started only for the schedule and you never opened it, it quits after the planned stop.
  - **Programme…** shows the station's programme guide where one is known (205 stations of ten providers on six continents, see *Programme guides* below, plus AzuraCast stations that publish a schedule): day chips (today and up to a week ahead), a **Now** card with progress, earlier programmes on request, and every upcoming programme with a two-line description (click for all) and a clock button that schedules a start at its beginning (click again to remove it). **Stop when the programme ends** (off by default) gives such a start the programme's length as its stop time. **Refresh** loads the guide again; stations without a guide keep **Schedule a start…** and **Open website**. The source line (“Programme data: ARD (WDR)”) is always shown.
  - **Settings › Programme guides & stations**: one row per continent with its station count, how many have a programme guide, when it was updated (or “Update available” after **Check for updates**), a switch for that continent's guides and **Update** (progress and Cancel), plus **Update all**. An update downloads the developer-signed guide list of that continent and reloads its stations from Radio Browser (see *Guide list updates* below). The maintainer tools are in `tools/guides/` (`mkguides.py` splits the registry by continent, `sign-guides.sh` signs the index).
- **Ask AI (`Ctrl+0`)**:
  - Built on the shared `plugin_ai.py` runner (vendored) with the installed AI agents that run without any tool (**Claude Code**, **Hermes**, **Oh My Pi**, **pi**) and the loopback model servers **llama-server**, **LM Studio** and **Ollama**; agents that keep tools (Codex, Antigravity CLI, Cursor CLI, GitHub Copilot, Grok, OpenClaw) are listed as *Not usable here* (see *Agents with tools are not used* below). Earth Radio Map makes no promise where a question ends up: every helper may pass it on (an agent to its provider, a model server or anything behind its port to a cloud model), and the app cannot check that. So before you send, the Ask AI page always shows where the question goes (the helper, and for a model server its address, e.g. “llama-server · gemma at 127.0.0.1:8080”) and the warning “<helper> may pass your question on to other services (for example a cloud model); Earth Radio Map cannot check this.” This notice cannot be dismissed and does not depend on the token usage hint (`radio/ask_ai.py` → `destination()`, `forwarding_warning()`; **Settings › AI** shows the same under the helper).
  - Five modes: **Topics scout**, **Station finder**, **Now playing** (automatically attaches sanitized active station, ICY song, or on-demand episode context), **Listening briefing** and **Programme & schedule**.
  - **Programme & schedule** answers “What's on Deutschlandfunk tomorrow evening?”, “Science programmes this week”, “Start WDR 5 tomorrow at 7 for an hour”, “Jeden Werktag um halb sieben Deutschlandfunk”, “Show my scheduled starts”, “Move the Deutschlandfunk start to 9” or “Delete tomorrow's start” (German and English, other languages through the AI). The AI only turns the request into a small checked form (station names, days copied from a 14-day calendar it is given, times, repeat, keywords); the app finds the programmes in the guides itself. A start, change or deletion is never saved by the answer: the card first shows the action and every affected start (time, stop time, days, station) with **Confirm** and **Cancel**, and only **Confirm** writes the schedule (`radio/programme_ai.py` → `confirm_answer()`), then offers **Undo**; **Cancel** saves nothing, and a start changed in the meantime is left alone: Confirm re-reads the schedule, compares every shown start and writes in one locked step (`ScheduleStore.update_if_unchanged()` / `delete_if_unchanged()`), so a deletion of several starts is applied completely or not at all, and **Undo** likewise checks under the same lock that the entry still matches the committed result (`delete_if_unchanged()` / `revert_if_unchanged()` / `restore_many_if_absent()`) before reversing it, so Undo never erases a later edit. Values it had to assume are marked (e.g. “today at 7” said at 14:00 → 19:00). Without an AI helper (the Ask AI tab then shows only with **Settings › AI › Ask AI: Always on**; on **Automatic** it appears once a helper is ready), or when the helper's answer is unusable after one retry, built-in German and English rules understand the request. Search results are grouped by day with **Schedule** (with Undo), **Programme…** and, while on air, **Play now**. With more than 30 hits the AI may rank at most 40 of them (it sees only ids, times, titles and short descriptions marked as untrusted data, and returns ids).
  - Strictly plain-text answers with clickable **Topic Search** and **Station Filter** action chips validated against allowlists — zero URLs are ever accepted from AI output.
  - Switch directly between **Automatic**, model server models (llama-server, LM Studio, Ollama) and installed CLI agents right in the Ask AI header (synced with **Settings › AI**), with quick entry points from the bottom transport bar (`✨` when playing) and Topic Search (`✨ Ask AI`) (both only open the page; nothing is sent before you click Ask), plus a closable token usage hint for AI agents (their plan limits or API tokens; llama-server and LM Studio use no API tokens of an online service).
  - One order everywhere, model servers first (`radio/ask_ai.py` → `helper_states()` / `choose_helper()`, `plugin_ai.py` → `automatic_order()`): llama-server and LM Studio, then Ollama, AI agents last — an order only, no promise. The drop-downs list helpers in that order, and **Automatic** (shown and asked alike) is the first ready one. A helper you chose that is not ready (an agent not signed in, a model server not running) is never replaced by another helper: the other Ask AI modes show it as an error naming that helper, and **Programme & schedule** understands the request with the built-in rules instead (nothing is sent).
- **Maprisma Radio Core**:
  - Public **Radio Browser** directory with DNS mirror discovery, failover, 24-hour local cache, 29 built-in starter stations, and live remote search augmentation.
  - 15 curated genre categories (`News`, `Jazz`, `Rock`, `Pop`, `Classical`, `Electronic`, `Chill & Lo-Fi`, `Hip-Hop & Soul`, `Blues`, `Metal`, `Folk & Country`, `World & Latin`, `Talk & Culture`, `Sports`), plus station sorting (**Popular**, **Bitrate**, **A–Z**, **Nearest**) and **HD** (≥128 kbps) / exact **GPS** filters.
  - Hardened `mpv` JSON IPC audio player with ICY song titles, live codec/bitrate display, **MPRIS2 / D-Bus** media controls (`org.mpris.MediaPlayer2.EarthRadioMap` for media keys, lock screen, and `playerctl`), **Sleep Timer** (`T`) with gentle 10-second fade-out, automatic reconnect with exponential backoff, and background playback when the window is hidden.
  - **Library (`Ctrl+2`) — Favorites, Recently Played & Songs I Heard** (`Favorites | Recent | Songs`) with **Mood Collections/Groups** filter chips, direct GTK 4 **drag-and-drop** reordering, quick-play slots `1`–`9` (top row & numpad), custom nicknames, **Add Custom Stream**, **M3U / PLS / JSON** playlist import/export, one-click **Maprisma Radio** favorites import, and heard song discovery with MusicBrainz/YouTube Music/Spotify lookup & CSV export.
  - **Persistent Transport Bar** (stays visible across every workspace, including **Settings** and **Schedule**): live 5-bar **mini equalizer**, media-aware **Previous / Next** (steps stations on live radio or queued episodes on-demand), direct **Up Next** button with live count badge, **More (`⋯`)** overflow menu consolidating **Ask AI**, **Surprise me**, **Car-Radio Scan Mode** (`X`, 12s preview skipping failed streams), and **Sleep Timer** (`T`, gentle 10s fade-out; active pills show only while running), connecting spinner, explicit **Retry** on stream error, click-to-copy active song title (`C`), and mouse-wheel volume adjustment.
  - **Resizable Right Panel & Active Filter Strip**: Toggle the optional right-hand **Stations** drawer or **Up Next** queue panel (`×` in header, toolbar `☰`, or queue badge button) and drag the divider to resize (width remembered). Active filters show as a summary strip with one-click **Reset** (clearing search, genre, HD, and GPS filters).
  - **Compact Mini-player Mode**: Switch between the full shell and a compact mini-player (**Favorites | Stations | Up Next** + persistent Now Playing bar) with **Mini-player** / **Full view**, or make it the startup default in **Settings › Window & Interface → Start in small view**.
  - Live Omarchy bar widget: turns theme green while playing, accent while connecting, and red on error; while a scheduled start is waiting it turns theme yellow when idle and shows a small dot, and its tooltip adds “Next: {station} · {Wed 07:00}”; left-click toggles the Widget Player overlay, right-click opens the quick menu (Play/Pause, Stop, Schedule, Widget/Mini/Full views, Settings, Quit), middle-click opens Settings.

## Languages and settings

Built-in support for 8 languages (**English, Deutsch, Français, Español, Italiano, Português, Nederlands, Polski**) selectable in Settings (`⚙`) alongside Appearance, Corners, Start in small view, Hide map column, Default Map Skin, Country Borders, Atlas Auto-Rotation, F12 Screenshots, Radio Directory refresh, and **AI** settings (`Ask AI` mode, `AI helper`, token usage hint, `Only send what I typed`, and `Include saved favorites`).

## Keyboard shortcuts

| Key | Action |
| :--- | :--- |
| `/` or `Ctrl+F` | Focus search in the active workspace |
| `Space` | Play / Pause |
| `S` | Stop playback |
| `M` | Mute / Unmute |
| `[` / `P` and `]` / `N` | Previous / Next station or queued episode |
| `R` | Surprise me (random station) |
| `F` | Favorite active station |
| `C` | Copy current song title / station |
| `X` | Toggle Car-Radio Scan Mode (12s preview) |
| `T` | Open Sleep Timer (15 / 30 / 60 / 90m / Off) |
| `1`–`9` | Play favorite slot 1–9 (including Numpad) |
| `Ctrl+1` | Open Explore (3D Globe / 2D Map / List) |
| `Ctrl+2` | Open Library (Favorites / Recent / Songs) |
| `Ctrl+3` | Open Topic Search |
| `Ctrl+4` | Open Schedule |
| `Ctrl+0` | Open Ask AI (when enabled) |
| `B` | Toggle country borders (2D map) |
| `0` / `Home` | Reset map or globe view |
| `Arrow keys` | Rotate globe, pan map, or seek ±15s (on-demand) |
| `+` / `-` | Zoom in / out |
| `?` | Show keyboard shortcuts sheet |
| `Esc` | Clear input → close Settings/Schedule → dismiss preview card → close right panel → clear cluster/search → hide window |
| `F12` | Save window screenshot to `~/Pictures/Earth Radio Map` |
| `Ctrl+Q` | Stop playback and quit |

## Network & attribution

Every web request (directory, Topic Search, map tiles, programme guides, guide lists) goes through one client, `radio/net.py` → `fetch()`
(audio goes through its streaming twin `open_stream()` behind the local relay, see “Audio streams” below):
HTTPS only, the host is resolved once and the request is refused when **any** answer is not a public address
(private, loopback, link-local, CGNAT, NAT64/6to4/Teredo, multicast, reserved), the connection goes to that
checked IP (TLS still verifies the real host name), every redirect is validated and pinned the same way, and
one overall deadline covers DNS, connect, TLS, headers and body (a watchdog closes a dripping connection).
Headers are capped at 64 KiB, bodies per caller (below). The plugin itself contacts no other host;
links (station homepage, episode page, song look-up) open in your browser only when you click them.

- **Radio Browser API** (`<mirror>.api.radio-browser.info`, mirrors found by DNS + reverse DNS of
  `all.api.radio-browser.info`, bounded to 6 s, with three fixed fallbacks; redirects only to other
  `*.api.radio-browser.info` servers; answers at most 12 MiB): public station metadata, cached for 24 hours in
  `$XDG_CACHE_HOME/omarchy-earth-radio-map/`, and a station click report (`/json/url/<uuid>`) when you play a
  directory station (never for your own custom streams, starter stations or Topic Search items).
- **Topic Search providers** (2 MiB per answer, at most 5 redirects, each to a public HTTPS host checked as above,
  e.g. a broadcaster's CDN; entity-free XML parsing, 10–15 min local cache in `topic_cache.json`), only when you
  search:
  - **ARD Audiothek** (`api.ardaudiothek.de/graphql`)
  - **Public radio RSS feeds** (fixed official feeds from Deutschlandfunk / Dlf Kultur / Dlf Nova, ORF Ö1, SRF,
    BBC, NPR, Radio France and CBC)
  - **iTunes Podcast Search & Lookup API** (`itunes.apple.com/search`, `itunes.apple.com/lookup`) — used for Topic Search, zero-login Apple Podcasts URL-to-RSS resolution, and public catalog track preview in Playlist Builder (only when you explicitly search or resolve a link).
- **Optional Streaming Integrations** (`radio/streaming.py`, only when explicitly triggered by the user — never polled in the background):
  - **Spotify Web API & PKCE OAuth** (`accounts.spotify.com`, `api.spotify.com`, localhost PKCE callback on `127.0.0.1` only while signing in): search tracks/episodes, browse playlists, and add to Spotify Connect Queue when you connect your own Spotify app Client ID in Settings.
  - **Apple Music & Amazon Music links**: DRM-protected tracks open via `xdg-open` (strict `https://` / `spotify:` allowlist, no shell) in your browser or desktop player (e.g. Cider); optional MusicKit Developer JWT queries `api.music.apple.com` only on explicit search. Playback controls sync back locally via MPRIS2.
- **Map tiles** (only from the fixed skin URLs in `radio/map_skins.py`, redirects only on the same host, at most
  1 MiB and 512×512 px checked from the header before decoding, max 2 concurrent requests per host, cached up to
  14 days / 2,500 files in `$XDG_CACHE_HOME/omarchy-earth-radio-map/tiles/`):
  - OpenStreetMap (`© OpenStreetMap contributors`)
  - Esri Canvas dark/light gray + labels, World Imagery, Boundaries & Places (`© Esri, Maxar, Earthstar
    Geographics, HERE, Garmin · © OpenStreetMap contributors`)
  - OpenTopoMap (`© OpenTopoMap (CC-BY-SA) · © OpenStreetMap contributors`)
- **Audio streams** are played by `mpv` (below) only when you start a station or episode, and **mpv only ever
  connects to a local relay** (`radio/relay.py` → `StreamRelay`), never to a station. Each play (live station,
  on-demand episode, custom stream, imported favourite or playlist entry) starts its own relay on `127.0.0.1` with
  a random port; mpv gets one URL of the form `http://127.0.0.1:<port>/r/<id>/<token>/<name>`, where the token is
  160 bits of HMAC under a random per-play key (compared in constant time; anything else answers 404, methods
  other than GET/HEAD 405, at most 8 connections). The relay is stopped on Stop, next station, error, reconnect,
  the end of an episode, pause of a live stream and quit. It fetches upstream only through `radio/net.py` →
  `open_stream()`, the same policy as `fetch()` (http or https here): the host is resolved once, refused when
  **any** answer is not public, the connection goes to that checked IP (TLS verifies the real name), and **every
  redirect hop** (at most 5) is validated and re-pinned the same way, so a station that redirects or changes its
  DNS answer to a LAN, loopback or link-local address is refused. Headers have one 15 s deadline; afterwards each
  read of the audio may wait at most 30 s (no size cap for live radio, read in 64 KiB pieces only as fast as mpv
  takes them), and every bounded read (sniffing the start, a playlist, an HLS key) has its own 15 s overall
  deadline. Only `Range`, `Icy-MetaData` and the app's User-Agent go upstream; only Content-Type (an `audio/*` or
  `video/*` media type, `application/ogg`, `application/mp4` or `application/octet-stream`, never a playlist or
  XML type), Content-Length, Content-Range, Accept-Ranges and icy-name/genre/br/metaint/description come back
  (control characters removed, 256 characters max; `icy-metaint` only when mpv asked for ICY metadata and
  between 1024 and 1,000,000, else the stream is refused), so seeking and ICY song titles keep working.
  - **Playlists and manifests are resolved by the relay, never by mpv.** A body whose start (with ICY metadata blocks removed, as FFmpeg
    does, and after up to eight ID3v2 tags) is text or looks like a playlist, manifest or markup, or whose Content-Type is a playlist/XML/text type,
    is never passed through: `.pls`/`.m3u` entries are validated and the first entry that connects through the
    same policy is played (eight attempts in all, at most two levels; later seeks go straight to that entry); an
    **HLS** playlist (`.m3u8`) is parsed strictly and written out again from its checked parts only, with
    **every URI** in it (variant playlists, media segments, `EXT-X-KEY`, `EXT-X-MAP`, `EXT-X-MEDIA`,
    `EXT-X-PART`, `EXT-X-PRELOAD-HINT`, `EXT-X-RENDITION-REPORT`, `EXT-X-I-FRAME-STREAM-INF`) replaced by its own
    relay URL with its own token, each fetched through the same client when mpv asks for it. A malformed
    attribute list (unclosed quote, backslash, duplicate or lower-case `URI`, a URL in any other attribute), an unknown tag
    that carries a URI or a non-http(s) URI refuses the stream; `#EXTINF` titles, comments, unknown tags without a
    URI and `EXT-X-SESSION-DATA` / `EXT-X-CONTENT-STEERING` / `EXT-X-DATERANGE` are dropped. **DASH** (`.mpd`,
    `application/dash+xml`) and other manifest formats are refused with a message.
  - mpv itself runs with `--http-proxy` set to the relay (any other HTTP request it might make lands on the relay
    and gets a 404), its libcurl backend off where it has one (`--curl-enabled=no --curl-max-redirects=0`, mpv
    0.42+), only FFmpeg's demuxers (`--demuxer=lavf`, so mpv's own playlist, EDL and cue parsers never run) limited
    to audio containers, MPEG-TS/MP4 and HLS (`format_whitelist`; no DASH, concat, SDP/RTSP), `max_redirects=0`
    and `protocol_whitelist=http,tcp,crypto` for both `--stream-lavf-o` and `--demuxer-lavf-o`, `--ytdl=no`,
    `--load-unsafe-playlists=no`, no scripts, no config and no proxy variables in its environment. Raw relay URLs
    never carry a playlist extension or Content-Type, so FFmpeg's HLS demuxer only reads the relay's own rewritten
    playlists. Refusals show in the transport bar (“Blocked stream on a private or unresolvable host”, “DASH
    streams are not supported”, …) in all 8 languages.
- **Programme guides** (`radio/programme.py`, registry `radio/data/programme_sources.json`), fetched only when you
  open **Programme…** or ask in **Programme & schedule**, never in the background; each answer at most 1 MiB,
  8 s, redirects only to the same host, only the hosts listed for its provider, at most 4 requests per host at a
  time and at most 60 files per Ask (cached files are free); XML parsed without DTDs or entities:
  - **Deutschlandradio** (`rdns.deutschlandradio.de`, RadioDNS SPI): Deutschlandfunk, Dlf Kultur, Dlf Nova
  - **ARD** (`de{wdr,swr,br,hr,mdr,rbb,sr,rb}.radiodns.ard.de`, RadioDNS SPI): 87 stations of the ARD broadcasters,
    source line “ARD (WDR)” etc.
  - **Global** (`epg.musicradio.com`, RadioDNS SPI): Capital, Heart, Classic FM, LBC, Radio X, Smooth …
  - **NPO** (`npo.radiodns.metadata.radio`, RadioDNS SPI): NPO Radio 1, 2, 5, 3FM, Klassiek, Blend, FunX
  - **BBC** (`rms.api.bbc.co.uk`, the schedule API of BBC Sounds): 17 national and nations stations
  - **ORF** (`audioapi.orf.at`): Ö1, Ö3, FM4 and the regional stations
  - **Sveriges Radio** (`spi.playsr.com`, RadioDNS SPI): P1, P2, P3, P4 (five regions), P4 Plus, P6 …
  - **ABC Australia** (`program.abcradio.net.au`, the ABC's programme search): RN, triple j, Double J, Classic,
    Jazz, Country, NewsRadio, Radio Australia and the local capital-city stations (one request per network and
    day; only the airings of the station's own service are kept)
  - **NPR Composer** (`api.composer.nprstations.org`, the station schedule widget of US public radio): KUNC,
    WUSF, KSUT, WCLK (times are the station's local time)
  - **AzuraCast** (the station's own stream host over HTTPS, `/api/station/<id>/schedule`): only for a
    station whose stream URL has the AzuraCast form (24 are listed in the registry, others are probed when you
    open their **Programme…**), never another host.

  The data is shown unaltered (only markup and control characters removed, long descriptions cut at 600
  characters), always with its source line (“Programme data: ARD (WDR)”), cached in
  `$XDG_CACHE_HOME/omarchy-earth-radio-map/programme_cache.json` (today's guide 30 min, other days 6 h, “no guide”
  answers 6 h, an AzuraCast station without a schedule 7 days; at most 64 stations / 4 MiB) and requested with a
  neutral user agent (`EarthRadioMap/0.7 (programme guide)`). A provider can be switched off by removing its
  block from the registry.
- **Guide list updates** (**Settings › Programme guides & stations**, `radio/guides.py`), only when you click
  **Check for updates**, **Update all** or a continent's **Update**, never in the background:
  - `raw.githubusercontent.com/uBruckhaus/omarchy-earth-radio-map/main/guides/` only (no redirects):
    `index.json` (≤ 64 KiB), `index.json.sig` (≤ 4 KiB) and `<continent>.json` (≤ 1 MiB) for Europe, North
    America, South America, Asia, Africa and Oceania.
  - The index is signed by the developer (`ssh-keygen -Y sign -n radio-guides`, principal `guides@radio`,
    Ed25519 key `SHA256:2r1zaEzpkQejNBRNSf4w5KL39N77YfaGpmzvGC1KiOo` built into the app) and checked with
    `ssh-keygen -Y verify` before anything is used; each continent file must match its sha256 in the signed
    index. An index older than the installed one, an unknown format, a bad signature or hash changes nothing
    (the message says why); without `ssh-keygen` (OpenSSH) updates are unavailable.
  - The lists are data only (guide addresses in the registry format above), never code, and are checked as
    strictly as the bundled registry: only the known provider types, hosts must be public DNS names, every URL
    https on its provider's hosts without user info or another port, at most 2,000 stations and 50 providers
    per file; unknown providers, fields or stations of another continent are dropped. A list's providers only
    serve that list's stations (they can never replace a bundled provider or another continent's), and a list
    never switches on or changes the AzuraCast stream probe.
  - An installed continent replaces the bundled guides of that continent; switching a continent off removes
    its programme guides. The bundled list stays the fallback.
  - The same Update also reloads that continent's stations from **Radio Browser** (above), country by country
    (`/json/stations/bycountrycodeexact/<CC>`, at most 60 countries and 250 stations each, with progress and
    Cancel), replacing only that continent's stations in the station cache.
- **Ask AI (`plugin_ai.py`)**: runs your chosen installed AI agent in its no-tools mode (no tools or MCP servers,
  an empty temporary folder, minimal environment) or talks to a loopback model server (`llama-server`, `LM Studio`, `Ollama`) over loopback HTTP only
  after verifying socket ownership. No URLs returned by AI are ever parsed or opened; action chips only run real
  Topic Searches or station filters.
- **Vector Borders & Coastlines**: Bundled Natural Earth 50m/110m geometry (`assets/world_map.json`, Public
  Domain).

## Requirements

- `python3` with PyGObject (`GTK 4.0`, `python-cairo`) and either `ffmpeg` + `pw-play` / `aplay` (stock Omarchy) or `mpv` (optional `python-numpy` for GPU-like shaded 3D Atlas raycasting; falls back cleanly to a pure-Cairo vector globe if absent).
- Optional: `gtk4-layer-shell` (`libgtk4-layer-shell.so.0`) for bar-anchored Wayland overlay mode on Widget Player and Mini-player (falls back cleanly to normal windows when unavailable), `ssh-keygen` (OpenSSH) to verify guide-list updates, `notify-send` (libnotify) for scheduled-start
  notifications while the window is hidden, systemd user session for starts while the app is closed.

## Maintainer notes

What Earth Radio Map does beyond its own folder, file → function, what starts it and how it is limited. It
never asks for root or administrator rights, installs no packages or autostart entries, and ships no executable
binaries. While at least one scheduled start is waiting it keeps one systemd **user** timer and its service (see
*Service management*); it removes both again when none is left.

`plugin_ai.py` at the plugin root is an unchanged copy of the shared library `omarchy-plugin-ai`
(its `vendor.py`, shared commit d4da9b8, API 5), imported through `radio/ask_ai.py`. The library's
`plugin_costs.py` is not shipped: Earth Radio Map never uses it.

- **Files it writes** (all private files are written atomically in the Python app: a 0600 temp file made with
  `O_EXCL|O_NOFOLLOW` in the same folder, then renamed; Python reads use `O_NOFOLLOW`, regular files only,
  size-capped. `BarWidget.qml` reads status, settings, schedules, and theme files via QuickShell's `FileView`
  API, which has no pre-read `O_NOFOLLOW` or byte-cap parameter; the widget rejects relative `XDG_RUNTIME_DIR`
  values and applies post-read JavaScript character-length (UTF-16 code unit) checks before `JSON.parse()` —
  65,536 chars for status/settings/colors, 262,144 chars for schedules (then caps parsed schedules at 100 entries)
  — and strict hex regex extraction for theme colors):
  - `~/.config/omarchy/earth-radio-map/` (`radio/stores.py`, `radio/podcasts.py`, `radio/playlists.py`, `radio/streaming.py`): settings, favorites, history, songs, last
    station, queue, `podcasts.json` (favorite/subscribed shows and episode resume progress, atomic `0600`, 4 MiB read cap), `playlists.json` (mixed audio playlists, atomic `0600`, 4 MiB read cap), `streaming_auth.json` & `streaming_favorites.json` (optional Spotify/Apple tokens and saved streaming links, atomic `0600`, 1 MiB read cap); `schedules.json` (`radio/schedules.py` → `ScheduleStore`: at most 100 starts and 256 KiB, each
    with a copy of its station that is re-checked like any station on every read) and its 0600 lock file
    `schedules.json.lock` (`flock`, serialises the app, the timer start and the in-app check).
  - `$XDG_CACHE_HOME/omarchy-earth-radio-map/programme_cache.json` (`radio/programme.py` → `ProgrammeService`):
    programme guide files as parsed items (title ≤ 200, description ≤ 600 characters, at most 400 items per file),
    least recently used stations dropped beyond 64 stations or 4 MiB.
  - `~/.config/omarchy/earth-radio-map/guides/` (0700, `radio/guides.py` → `GuideUpdater`): the verified
    `<continent>.json` files and `state.json` (list version, per continent the installed sha256, update times
    and the on/off switch); an installed file whose bytes no longer match the recorded sha256 is ignored.
  - `$XDG_CONFIG_HOME/systemd/user/omarchy-earth-radio-map-schedule.service` and `.timer` (`radio/schedules.py` →
    `TimerSync.sync()`), only while a scheduled start is waiting and only for the installed plugin (a copy outside
    `~/.config/omarchy/plugins/` never writes them), see *Service management*.
  - `~/.cache/omarchy-earth-radio-map/` (`radio/radio_browser.py`, `radio/topic_search.py`,
    `radio/tile_cache.py`): directory cache, Topic Search cache, map tiles (pruned, see above). On start,
    `remove_legacy_cache_dirs()` deletes only `*.tile` files (and then empty folders) of four dropped tile
    sources inside that cache folder, never following links.
  - `$XDG_RUNTIME_DIR` (must be this user's own 0700 folder; else a private `/tmp/earth-radio-map-<uid>`, made
    0700 and refused when it is a link, not yours or group/other-accessible): the singleton PID record
    (`pid:starttime` only), the toggle's request and 0600 lock files and the bar icon's status file; mpv's IPC socket
    (`radio/mpv_player.py`) in `$XDG_RUNTIME_DIR/omarchy-earth-radio-map/mpv-<pid>-<n>.sock` (fallback
    `/tmp/omarchy-earth-radio-map-<uid>/`, same checks).
  - Ask AI's shared run log `~/.local/state/omarchy-plugin-ai/runs.json` (+ `runs.lock`), one entry per question
    (plugin, task, agent, token counts, ok and a short result or error note; not the question), shared with the
    author's other plugins.
  - Only on a click: **Export** favorites (M3U / JSON) and songs (CSV, spreadsheet formulas neutralised) to
    `~/Music/Earth Radio Map …`, **F12** window screenshots to `~/Pictures/Earth Radio Map/` (switchable off).
- **Files it reads from elsewhere:** a playlist you pick in the file chooser (M3U / PLS / JSON, at most 512 KiB
  and 500 entries, every URL validated), Maprisma Radio's `~/.config/maprisma-radio/favorites.json` only on
  **Import favorites from Maprisma Radio** (Settings or the Favorites ⋮ menu), Hyprland's rounding (`hyprctl getoption decoration:rounding -j`, else the Lua
  config read-only, own regular file, 256 KiB cap) and Omarchy's theme colours. For Ask AI's helper list
  (`plugin_ai.py` → `helpers()`): `~/.pi/agent/settings.json` and `~/.hermes/config.yaml` (only the default
  model name, for the helper's label; own regular files), `/proc/net/tcp` and `tcp6` (who listens on the model server ports), and whether
  an agent's sign-in file exists (never its contents).
- **Outbound hosts** (public HTTPS metadata requests go through `radio/net.py` → `fetch()` and HTTPS/HTTP audio
  streams go through `radio/net.py` → `open_stream()` behind `StreamRelay`, see *Network & attribution*;
  the station catalog loads on window open from cache, refreshing from Radio Browser when missing or stale, a
  saved 2D map view can fetch uncached tiles on open, a scheduled start can open a stream and send a Radio Browser
  click report without user presence, and local Ollama/model-server calls use direct loopback HTTP; all other
  requests are triggered by user action): Radio Browser mirrors, the Topic Search providers and the map tile servers as before,
  and new in 0.7.0:
  - **Widget Player podcasts** (`radio/podcasts.py` → `PodcastClient`, added in `v0.9.0`): only when you submit a
    podcast search or open/play a podcast show — `itunes.apple.com/search?entity=podcast` (2 MiB, 10 s, no cover images
    fetched) and arbitrary public HTTPS podcast RSS feed URLs returned by that search or saved in `podcasts.json`
    (`radio.net.fetch()`, max 3 redirects, 12 s timeout, 2 MiB body cap with `allow_truncate=True`, validated by
    `parse_safe_xml()` blocking `<!DOCTYPE`/`<!ENTITY>` across all encodings).
  - only when you open **Programme…** or ask in **Programme & schedule** (`radio/programme.py` →
    `ProgrammeService.fetch_file()`, 1 MiB, 8 s, redirects only to the same host, at most 4 requests per host and
    60 files per Ask): `rdns.deutschlandradio.de`, `de{wdr,swr,br,hr,mdr,rbb,sr,rb}.radiodns.ard.de`,
    `epg.musicradio.com`, `npo.radiodns.metadata.radio`, `spi.playsr.com`, `rms.api.bbc.co.uk`,
    `audioapi.orf.at`, `program.abcradio.net.au` (at most 4 pages per day), `api.composer.nprstations.org`, and
    an AzuraCast station's own stream host (`/api/station/<shortcode>/schedule`, port 443 only). The hosts come
    from the provider entries of the registry; every URL is rebuilt from a checked template and checked again
    before the request.
  - only on **Check for updates** / **Update** / **Update all** in Settings (`radio/guides.py` →
    `GuideUpdater`): `raw.githubusercontent.com/uBruckhaus/omarchy-earth-radio-map/main/guides/` (no redirects,
    index 64 KiB, signature 4 KiB, continent file 1 MiB), then the Radio Browser country lists of that continent
    (`radio/radio_browser.py` → `fetch_continent()`, at most 60 countries × 250 stations). The repository's own
    `guides/` folder is that published data (signed, never code); the plugin never reads it from its checkout.
  - only on **Search Hugging Face** / **Install** / **Ask AI advisor** inside **Settings › AI & Models › Local
    Translation Models** (never in the background): searches `huggingface.co` for GGUF models, optionally asks
    your selected AI helper via `plugin_ai.py` to recommend a model, or asks your local Ollama server
    (`127.0.0.1:11434`) to pull a chosen model tag (Ollama performs the downstream model download itself).
  - **Optional Music Streaming** (`radio/streaming.py`, only when configured by the user; never sent Ask AI prompts):
    Spotify PKCE (`accounts.spotify.com`, `api.spotify.com`, temporary loopback listener on
    `127.0.0.1:8888/callback` with ephemeral fallback, 5 s per-socket timeout, CSRF `state` check) and Apple Music
    (`api.music.apple.com`). Authenticated requests refuse 3xx redirects, enforce a wall-clock deadline and a 2 MiB
    response cap; credentials and favorites persist in `0600` private files (`streaming_auth.json`,
    `streaming_favorites.json`). Amazon Music links are validated against an explicit `music.amazon.*` host allowlist
    and opened in the browser. A one-shot private `relaunch_state.json` (`0600`) carries podcast position and
    sleep/stop timer deadlines across Full ↔ Widget relaunch and is deleted immediately on startup.
  - External media discovery (`MprisBridge` via `gdbus`) uses argv lists with no shell, a 64 KiB `bounded_output`
    cap, and discards stdout/stderr on transport calls.
- **Signals and the singleton** (`earth-radio-map-toggle`): `SIGUSR1` only to a process that is this user's,
  whose `/proc/<pid>/exe` is the toggle's own Python, whose script argument resolves to this plugin's own
  `earth_radio_app.py` and whose start time matches the record. Requests are passed as a NUL-separated private
  file (at most 64 KiB / 16 words). Only when it runs as the schedule service (`INVOCATION_ID` set and
  `--run-scheduled` given) and the app is not running yet does the toggle `exec` Python in the foreground (the app
  has to stay the service's main process); every other start stays detached as before.
- **Subprocesses** (argv lists, never a shell):
  - `mpv` (`radio/mpv_player.py` → `_spawn_and_connect_mpv()`, argv from `mpv_command()`) with `--no-config
    --ytdl=no --load-scripts=no --load-unsafe-playlists=no --no-video --sid=no --demuxer=lavf`, the relay as
    `--http-proxy`, the curl backend off, `max_redirects=0,protocol_whitelist=[http,tcp,crypto]` for the stream and
    the demuxer plus the demuxer `format_whitelist`, its own session, an environment without `*_proxy` variables.
    It never gets a remote URL: only this play's relay URL, through its private JSON IPC socket (`loadfile`), never
    on the command line. To know whether this mpv has the curl options, `mpv --no-config --list-options` is run
    once (5 s, 1 MiB output cap). mpv is started on the first play and stays idle between plays (Stop only stops
    playback over IPC); it is quit when the app quits.
  - `ffmpeg` + `pw-play` / `aplay` fallback (`radio/mpv_player.py` → `_start_ffmpeg_locked_spawn()`, argv from
    `ffmpeg_command()` and `audio_sink_command()`): used automatically when `mpv` is not installed (such as stock
    Omarchy 4.6+). `ffmpeg` receives only the local `StreamRelay` URL (never a remote URL) with the same
    `-protocol_whitelist http,tcp,crypto`, `-format_whitelist`, `-max_redirects 0`, `-http_proxy`, and stripped
    `*_proxy` environment, decoding to raw 48 kHz stereo `s16le` PCM on stdout while Python scales volume/mute and
    pipes to `pw-play --raw` (or `aplay -t raw`). Both processes are terminated on stop, pause, seek, error, or quit.
  - AI agents (`plugin_ai.py` → `ask()`), only after you submit a question on the **Ask AI** page or submit the
    model advisor form in **Settings › Local Translation Models** (the advisor sends your reply language, the
    public model catalog, and a default question if blank; it is separate from the Ask AI composer's **Only send
    what I typed** setting): Claude Code, Hermes, Oh My Pi
    or pi (the agents without tools), whichever is installed and chosen, each in its no-tools mode, in a new empty temporary folder, its own process group, a
    minimal environment, `prlimit --fsize` 256 MiB, at most 240 s and a 512 KiB answer. Every helper receives the
    question on stdin and never in process arguments (`plugin_ai.py` → `ask_argv()` refuses any helper whose argv
    would carry prompt text), so other local users cannot see questions or approved favorite names in the process
    list. With **Only send what I typed** enabled (in the
    Ask AI composer or **Settings › AI**), every request sends strictly your typed text (plus the 14-day local
    calendar in Programme & schedule) — no playing station, recent songs, station list, or pass-2 programme ranking.
    Otherwise, a question holds your typed text, the playing station's verified public catalog metadata (name, place,
    tags, language, current song — only when the playing station's UUID and stream URL match the public directory;
    imported, custom, or unverified station records and custom nicknames are excluded) or on-demand episode (title,
    broadcaster, show, summary), the current Topic Search query, in Now playing and Station finder up to five recently
    heard song titles from verified public catalog stations only and, in Station finder, up to 15 names of top public
    directory stations; in Programme & schedule the typed text, the local date, weekday, time zone and a 14-day
    calendar, up to 60 public guide-registry station names for your system locale (saved favorites and custom nicknames
    are off by default; see *Saved favorites and AI* below) and, only to rank more than
    30 hits, up to 40 programme lines from the guides (marked as untrusted data; limited to named or locale-country
    stations unless favorites sharing is on); never files or paths. Unless you approved the asked helper for saved
    favorites, a request names stations through the public guide registry alone (a nickname, typed or as part of
    a word, names no station) and a search without a named station covers your locale's country only, not your
    favorites or their countries (`radio/programme_ai.py` → `ask_station_inputs()`). Model servers get the answer form as a JSON
    schema (`response_format` for llama-server and LM Studio, `format` for Ollama, temperature 0). The answer is plain-text data; its action chips are checked against fixed lists and never run.
    Agent sign-in is judged by its sign-in file existing or its key variable being set; contents are never read.
  - **Saved favorites and AI** (one rule): saved favorite names and custom nicknames only go to a helper you
    approved for them, by its id, and only to an AI agent: **Include saved favorites** (Ask AI composer in
    Programme & schedule, or **Settings › AI**) first asks “Send saved favorites to <destination>?”, naming the
    helper, with the forwarding warning above; nothing is sent before you accept. **Never to a model server**
    (0.7.15, `radio/ask_ai.py` → `can_share_favorites()`, `plugin_ai.py` → `takes_private_data()`): what answers
    at a loopback address (the server, an `ssh -L` or container forward, a proxy to a cloud model) cannot be
    identified beyond its account, so such an approval could only follow the address. For a model server the
    option is off and explains why; approvals stored for one are cleared, and `plugin_ai.ask(approved=…)`
    refuses a server model anyway. The approval is stored for that one agent
    (`ai_share_favorites_helper` = `<id>|agent|approved`), choosing another helper clears it, and switching the
    option off takes it back. An approval saved by 0.7.13 or earlier (`<id>|approved` or `<id>|local`) no
    longer counts: you are asked again. Requests with favorites carry `approved=(<id>,)`, and
    `radio/ask_ai.py` → `AskRunner.run()` refuses any other helper before anything is sent
    (`radio/programme_ai.py` → `run_programme_ask()` sets an empty approval whenever favorites are included
    without one; the built-in rules answer instead). Every request to a model server (questions only, never
    favorites) is checked on the connection itself (`plugin_ai.py` → `check_peer()`, after connecting and
    before the first byte: the socket that accepted it, from `/proc/net/tcp(6)`, belongs to your account or a
    system service), not on a listener seen earlier.
  - **Agents with tools are not used** (0.7.15): every question carries station names, stream titles or
    programme lines from the web, so it only goes to helpers without any tool: model servers, Claude Code
    (`--tools "" --strict-mcp-config`), Hermes (`-t todo`), Oh My Pi (`--no-tools`) and pi (`--no-tools --no-mcp`).
    GitHub Copilot (MCP servers of your own Copilot settings cannot all be switched off), Codex (its read-only
    sandbox can read files), Antigravity, Cursor, Grok and OpenClaw are listed as **Not usable here** and never
    asked; `AskRunner.run()` and `plugin_ai.ask(external=True)` refuse them before anything is sent.
  - `ssh-keygen -Y verify` (`radio/guides.py` → `verify_signature()`), only after you click Check / Update in
    *Programme guides & stations*: fixed argv (no shell), the index on stdin, the signature and a one-line
    allowed-signers file in a private temporary folder, `PATH=/usr/bin:/bin`, 10 s; its output is not read,
    only the exit code counts.
  - `notify-send` (`radio/notify.py`, argv after `--`, text stripped of control characters and `<>&` escaped) for
    “Scheduled start: …”, “Missed scheduled start: … at …” (one per check) and “Scheduled start failed: …” while
    the window is hidden; a scheduled start never shows or raises the window.
  - `systemctl --user` (`radio/schedules.py` → `default_systemctl_runner()`, 15 s each, output discarded):
    `daemon-reload`, `enable` and `restart omarchy-earth-radio-map-schedule.timer` when the unit files change or
    the app has not itself loaded and started exactly these unit files with every step succeeding (a new
    process, or any failed step: matching files alone never count), or `is-enabled --quiet` / `is-active --quiet`
    say the timer is not running; any step that fails is reported on the
    Scheduled starts page (and as one notification at quit) and retried every minute, never taken for armed; and
    `disable --now` of that timer plus `daemon-reload` when no start is left. It runs when the app starts, after
    every schedule change or start (debounced) and at quit when a sync is still pending or the last one failed, only for the installed
    plugin. No other unit is ever touched by it.
  - `wl-paste` for pastes into text fields (`ui/input_guard.py`, see below); `hyprctl` (read-only, output
    capped at 64 KiB) and `grim` for F12, only when the focused window is this app's own; `mise which <agent>`
    only when a mise shim for that agent exists.
- **Local network listener** (`radio/relay.py` → `StreamRelay.start()`): while a station or episode plays, one
  HTTP server on `127.0.0.1` (random port, never another interface) for mpv/ffmpeg only; on Linux it binds
  loopback access to the current effective user via `/proc/net/tcp` (and `/proc/net/tcp6`), rejecting other local
  accounts with `403 Forbidden` even if they read the URL from process arguments. It serves nothing without the
  per-play 160-bit token, answers GET/HEAD only, handles at most 8 connections, caps request heads at 8 KiB within
  one 3 s deadline and is closed with every open connection on Stop, next station, error, reconnect, the end of an
  episode and quit. Its upstream requests follow the
  policy described under “Audio streams” above.
- **Model servers** (`plugin_ai.py` → `helpers()`, `local_http()`): when the window starts, when Settings opens
  and on the Ask AI page's ↻ button, the plugin asks `127.0.0.1` (only IPv4 loopback, never `::1`) on ports 8080 (llama-server), 11434 (Ollama) and 1234
  (LM Studio) for their model lists, and sends a question there only when you ask. A port is used only when
  every socket listening on it belongs to you or to a system service; plain loopback HTTP on its own socket to
  `127.0.0.1:<port>`, the one endpoint the Ask AI page and the favorites approval name (no IPv6 fallback; no proxy variables, no redirects followed: any 3xx is an error), one deadline per request
  and a 1 MiB reply cap. Each question is exactly one request (`_ask_server()`): a 503 (“still loading”), a refused
  answer schema or any other failure is an error, never a second or weaker request. The ownership check is no
  promise where a question ends up: the server (or a proxy listening on its port) may pass it on, which is why the
  Ask AI page always names the destination and shows the forwarding warning. As a best-effort extra, Ollama's known cloud models (`…-cloud` / `:cloud`, or listed with `remote_host`) are not listed, and an
  ask to one is refused (`_ask_server()` checks the model list first). When the app quits (Ctrl+Q, `--quit`, MPRIS Quit, a
  stop signal; hiding the window keeps it), a model that one of its own questions loaded is unloaded again (llama-server `POST /models/unload`, Ollama `keep_alive: 0`), never another one.
- **Service management** (`plugin_ai.py` → `_start_server()`): when you ask a llama-server model whose server is
  not running, `systemctl --user start --no-block llama-server.service` (port 8080), only when that user unit
  exists. `ollama.service` is never started for a question (a chosen Ollama model that is down is an error naming
  it). Nothing else is started, and a unit is never stopped.
- **Service management for scheduled starts** (`radio/schedules.py` → `TimerSync`, units in
  `$XDG_CONFIG_HOME/systemd/user/`, written atomically, 0644): before writing, replacing, disabling or removing
  either file, `TimerSync.sync()` verifies ownership of both paths (regular file owned by the current user, never a
  symlink or directory, carrying Earth Radio Map's own header marker and unit signature). If either path already holds
  a foreign local file or symlink, `TimerSync.sync()` refuses without modifying, deleting or running `systemctl`. New
  unit files are created exclusively so a concurrent local file is never overwritten.
  - `omarchy-earth-radio-map-schedule.service` is static and holds no user data: `Type=simple`,
    `ExecStart=<installed plugin>/earth-radio-map-toggle --run-scheduled`, `ConditionPathExists=` that same path,
    `Requisite=` and `After=graphical-session.target`. The path is the plugin's canonical folder and is refused
    when it has any character outside `A–Z a–z 0–9 . _ / + -`.
  - `omarchy-earth-radio-map-schedule.timer` holds only `OnCalendar=YYYY-MM-DD HH:MM:SS UTC` of the earliest
    waiting start, `AccuracySec=1s`, `Persistent=true`, `WantedBy=timers.target`. It is rewritten after every
    schedule change and after every start; with no start left (or **Pause all** on) the owned timer is disabled and
    both owned unit files are deleted.
  - `--run-scheduled` reads `schedules.json` itself (no station or URL on any command line), plays the due station
    hidden and re-arms the timer. Station names and URLs never reach the unit files.
  - While the app runs it also checks every 15 s and when `schedules.json` changes (a timer that elapses while
    the service is still active is dropped by systemd); the file lock and a 90-second guard keep a start from
    firing twice.
- **D-Bus:** the window owns `org.mpris.MediaPlayer2.EarthRadioMap` on the session bus (MPRIS2 media keys);
  method calls only map to
  Raise/Quit and play/pause/stop/next/previous/seek/volume of the player. The published metadata (title,
  station/broadcaster, length) includes, for an on-demand Topic Search episode, its HTTPS cover image URL from
  the provider as `mpris:artUrl` (only URLs that pass `is_safe_https_url()`; live stations have none). The
  plugin never downloads that image itself, but a desktop media widget reading MPRIS may fetch it directly,
  without the `radio/net.py` checks.
- **Input from other programs is bounded:** clipboard pastes (Ctrl+V, Shift+Insert, the context menu) into
  every text field are read by `ui/input_guard.py` → `read_bounded_clipboard()` on a worker thread: at most
  4 KiB and one 2 s deadline, control characters removed; GTK's own paste and text-drop handlers are removed and
  middle-click primary paste is off. Remote text (station names, tags, feed titles and summaries, ICY titles,
  AI answers) is shown in plain-text labels (`use_markup` off) and stripped of control characters; the bar
  icon drops `<`, `>`, `&` and control characters from its tooltip.

## Install & remove

```bash
omarchy plugin add ubruckhaus.earth-radio-map
omarchy bar put ubruckhaus.earth-radio-map --section right
```

To remove the plugin:

```bash
omarchy plugin remove ubruckhaus.earth-radio-map
```

Optional cleanup of local settings and caches:

```bash
rm -rf ~/.config/omarchy/earth-radio-map ~/.cache/omarchy-earth-radio-map
```

Delete your scheduled starts (or switch **Pause all** on) before removing the plugin and the app removes its timer
itself. Otherwise remove it by hand (a leftover unit does nothing once the plugin folder is gone):

```bash
systemctl --user disable --now omarchy-earth-radio-map-schedule.timer
rm -f ~/.config/systemd/user/omarchy-earth-radio-map-schedule.{service,timer}
systemctl --user daemon-reload
```

(`~/.local/state/omarchy-plugin-ai/` is Ask AI's run log shared with other plugins; remove it only if none of
them is installed.)

