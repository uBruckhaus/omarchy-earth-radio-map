# Earth Radio Map

An Omarchy desktop plugin based on **Maprisma Radio** that lets you explore live internet radio stations across the planet on both an **animated 3D Earth Atlas** and **interactive OpenStreetMap continent tabs** with smooth scroll-zooming, country borders, and switchable map skins.

## Features

- **Animated 3D Earth Atlas (`Ctrl+1`)**: Interactive orthographic 3D globe with real-time UTC **Day/Night solar terminator** & twilight glow, atmospheric rim glow, drag momentum inertia, idle auto-rotation, smooth cubic ease-out fly-to animation, spatial station clusters, and pulsing active broadcast beacons.
- **Interactive OpenStreetMap World & Continent Tabs (`Ctrl+2`–`Ctrl+8`)**: Dedicated tabs for **World**, **Europe**, **North America**, **South America**, **Asia**, **Africa**, and **Oceania** (wrapping cleanly across the ±180° antimeridian) on a GPU-accelerated GTK 4 slippy-tile engine.
- **Switchable Map Skins**: Switch instantly between **Dark**, **Light** (Esri dark/light gray canvas with labels), **Standard OSM**, **Satellite**, **Hybrid** (Satellite + labels), and **Terrain**. No API key needed. Skins also adapt the 3D Atlas palette. On HiDPI screens satellite imagery loads one zoom level deeper for sharp pictures.
- **Country Borders Overlay**: Crisp vector country borders from Natural Earth (public domain) rendered over every map skin with a one-click **Borders** toggle.
- **Modular Topic Search (`Ctrl+9`) & On-Demand Playback**:
  - Search national & international public radio stories and podcasts by topic across **ARD Audiothek** (GraphQL), curated official RSS feeds (**Deutschlandfunk, Dlf Kultur, Dlf Nova, ORF Ö1, SRF, BBC World Service, NPR, Radio France, CBC**), and **iTunes Podcast Search** — zero API keys required.
  - Filter by **Language** (`All`, `DE`, `EN`, `FR`), **Broadcaster**, and **Sort** (`Relevance` / `Newest`), with 10-minute query cache, 15-minute RSS feed cache, partial-error / geo-block banners, and quick-topic suggestion chips.
  - **On-Demand Seek Bar** (`−15s` / `+15s`, scrubbable timeline, `mm:ss / mm:ss`, `● ON DEMAND` badge) that automatically appears for on-demand episodes and hides for live radio, plus a persistent **Queue** tab (`Favorites | Recent | Songs | Queue`) with automatic playback advance at episode end.
- **Ask AI (`Ctrl+0`)**:
  - Built on Uwe's shared `plugin_ai.py` runner supporting installed AI coding agents (**Claude Code**, **Codex**, **Antigravity CLI**, **Cursor CLI**, **GitHub Copilot**, **Grok**, **Hermes**, **Oh My Pi**, **OpenClaw**, **pi**) and free local LLMs (**Ollama**, **llama-server**, **LM Studio**).
  - Four radio modes: **Topics scout**, **Station finder**, **Now playing** (automatically attaches sanitized active station, ICY song, or on-demand episode context), and **Listening briefing**.
  - Strictly plain-text answers with clickable **Topic Search** and **Station Filter** action chips validated against allowlists — zero URLs are ever accepted from AI output.
  - Switch directly between **Automatic**, installed CLI agents, and free local LLMs right in the Ask AI header (synced with **Settings › AI**), with quick entry points from the bottom transport bar (`✨` when playing) and Topic Search (`✨ Ask AI`), plus a closable token usage hint (hidden automatically for local LLMs).
- **Maprisma Radio Core**:
  - Public **Radio Browser** directory with DNS mirror discovery, failover, 24-hour local cache, 29 built-in starter stations, and live remote search augmentation.
  - 15 curated genre categories (`News`, `Jazz`, `Rock`, `Pop`, `Classical`, `Electronic`, `Chill & Lo-Fi`, `Hip-Hop & Soul`, `Blues`, `Metal`, `Folk & Country`, `World & Latin`, `Talk & Culture`, `Sports`), plus station sorting (**Popular**, **Bitrate**, **A–Z**, **Nearest**) and **HD** (≥128 kbps) / exact **GPS** filters.
  - Hardened `mpv` JSON IPC audio player with ICY song titles, live codec/bitrate display, **MPRIS2 / D-Bus** media controls (`org.mpris.MediaPlayer2.EarthRadioMap` for media keys, lock screen, and `playerctl`), **Sleep Timer** (`T`) with gentle 10-second fade-out, automatic reconnect with exponential backoff, and background playback when the window is hidden.
  - **Favorites, Recently Played & Songs I Heard** sidebar (`Favorites | Recent | Songs`) with **Mood Collections/Groups** filter chips, direct GTK 4 **drag-and-drop** reordering, quick-play slots `1`–`9` (top row & numpad), custom nicknames, **Add Custom Stream**, **M3U / PLS / JSON** playlist import/export, one-click **Maprisma Radio** favorites sync, and heard song discovery with MusicBrainz/YouTube Music/Spotify lookup & CSV export.
  - Transport bar with live 5-bar **mini equalizer**, **Car-Radio Scan Mode** (`X`, 12-second preview skipping failed streams), **Previous / Next** station surfing, connecting spinner, explicit **Retry** on stream error, click-to-copy active song title (`C`), mouse-wheel volume adjustment, and smart **Surprise me** (`R`).
  - Three resizable columns (favorites · map · station list): drag the dividers to resize, widths are remembered. Hide or show the side columns with `‹` / `›` in their headers or `★` / `☰` in the top bar.
  - Live Omarchy bar widget: turns theme green while playing, accent while connecting, and red on error; left-click toggles window, right-click toggles play/pause, middle-click opens Settings.

## Languages and settings

Built-in support for 8 languages (**English, Deutsch, Français, Español, Italiano, Português, Nederlands, Polski**) selectable in Settings (`⚙`) alongside Appearance, Corners, Default Map Skin, Country Borders, Atlas Auto-Rotation, F12 Screenshots, Radio Directory refresh, and **AI** settings (`Ask AI` mode, `AI helper`, and token usage hint).

## Keyboard shortcuts

| Key | Action |
| :--- | :--- |
| `/` or `Ctrl+F` | Focus global search |
| `Space` | Play / Pause |
| `S` | Stop playback |
| `M` | Mute / Unmute |
| `[` / `P` and `]` / `N` | Previous / Next station |
| `R` | Surprise me (random station) |
| `F` | Favorite active station |
| `C` | Copy current song title / station |
| `X` | Toggle Car-Radio Scan Mode (12s preview) |
| `T` | Cycle Sleep Timer (15 / 30 / 60 / 90m / Off) |
| `1`–`9` | Play favorite slot 1–9 (including Numpad) |
| `Ctrl+1`–`Ctrl+8` | Switch Atlas 3D / World / Continent tabs |
| `Ctrl+9` | Open Topic Search tab |
| `Ctrl+0` | Open Ask AI tab (when enabled) |
| `B` | Toggle country borders (2D map) |
| `0` / `Home` | Reset map or globe view |
| `Arrow keys` | Rotate globe, pan map, or seek ±15s (on-demand) |
| `+` / `-` | Zoom in / out |
| `?` | Show keyboard shortcuts sheet |
| `Esc` | Clear input / close settings / clear cluster / hide window |
| `F12` | Save window screenshot to `~/Pictures/Earth Radio Map` |
| `Ctrl+Q` | Stop playback and quit |

## Network & attribution

- **Radio Browser API** (`*.api.radio-browser.info`): Fetches public station metadata and reports station clicks (`/json/url/<uuid>`) to support the community directory (never called for topic/on-demand items). Cached for 24 hours in `$XDG_CACHE_HOME/omarchy-earth-radio-map/`. Stream URLs are validated to HTTP/HTTPS and literal loopback/LAN IPs are blocked (DNS rebinding at `mpv` connect time remains possible for untrusted third-party streams).
- **Topic Search Providers** (HTTPS-only, 2 MiB response cap, entity-safe XML parsing, 10–15 min local cache in `topic_cache.json`):
  - **ARD Audiothek** (`api.ardaudiothek.de/graphql`)
  - **Public Radio RSS Feeds** (official feeds from Deutschlandfunk / Dlf Kultur / Dlf Nova, ORF Ö1, SRF, BBC, NPR, Radio France, and CBC)
  - **iTunes Podcast Search API** (`itunes.apple.com/search`)
- **Map Tiles**: Loaded on demand (max 2 concurrent requests per host, cached up to 14 days in `$XDG_CACHE_HOME/omarchy-earth-radio-map/tiles/`) from allowlisted endpoints:
  - OpenStreetMap (`© OpenStreetMap contributors`)
  - Esri Canvas dark/light gray + labels, World Imagery, Boundaries & Places (`© Esri, Maxar, Earthstar Geographics, HERE, Garmin · © OpenStreetMap contributors`)
  - OpenTopoMap (`© OpenTopoMap (CC-BY-SA) · © OpenStreetMap contributors`)
- **Ask AI (`plugin_ai.py`)**: Runs your chosen installed AI agent without tools (no shell, no files, minimal environment) or talks to your local LLM server (`Ollama`, `llama-server`, `LM Studio`) over loopback HTTP only after verifying socket ownership. No URLs returned by AI are ever parsed or executed; action chips only run real Topic Searches or station filters.
- **Vector Borders & Coastlines**: Bundled Natural Earth 50m/110m geometry (`assets/world_map.json`, Public Domain).

## Requirements

- `python3` with PyGObject (`GTK 4.0`, `python-cairo`) and `mpv` (optional `python-numpy` for GPU-like shaded 3D Atlas raycasting; falls back cleanly to a pure-Cairo vector globe if absent).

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

