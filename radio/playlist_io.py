"""Safe playlist import/export (M3U, PLS, JSON), Song Log CSV export, and cross-app sync."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import urllib.parse
from pathlib import Path

from .paths import atomic_write_bytes, read_json_file, read_regular_nofollow
from .station import RadioStation, is_safe_stream_url, sanitize_text
from .stores import SongLogEntry

MAX_PLAYLIST_BYTES = 512 * 1024
MAX_PLAYLIST_ENTRIES = 500


def _custom_uuid(stream_url: str) -> str:
    digest = hashlib.sha256(stream_url.strip().encode("utf-8")).hexdigest()[:16]
    return f"custom-{digest}"


def create_custom_station(
    *,
    name: str,
    stream_url: str,
    homepage: str = "",
    country: str = "",
    country_code: str = "",
    state: str = "",
    tags: list[str] | tuple[str, ...] = (),
    group: str = "",
) -> RadioStation | None:
    """Create a validated custom RadioStation from user input."""
    url = stream_url.strip()
    if not is_safe_stream_url(url):
        return None
    return RadioStation.create(
        uuid=_custom_uuid(url),
        name=sanitize_text(name, 140) or url,
        stream_url=url,
        homepage=homepage.strip() if is_safe_stream_url(homepage) else "",
        tags=list(tags),
        country=country,
        country_code=country_code,
        state=state,
        group=group,
    )


def parse_m3u(text: str) -> list[RadioStation]:
    stations: list[RadioStation] = []
    seen_urls: set[str] = set()
    pending_name = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            comma = line.find(",")
            if comma >= 0:
                pending_name = sanitize_text(line[comma + 1 :], 140)
            continue
        if line.startswith("#"):
            continue
        if is_safe_stream_url(line) and line not in seen_urls:
            seen_urls.add(line)
            st = create_custom_station(name=pending_name or line, stream_url=line)
            if st is not None:
                stations.append(st)
                if len(stations) >= MAX_PLAYLIST_ENTRIES:
                    break
        pending_name = ""
    return stations


def parse_pls(text: str) -> list[RadioStation]:
    files: dict[str, str] = {}
    titles: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line or line.startswith("[") or line.startswith("#") or line.startswith(";"):
            continue
        key, val = line.split("=", 1)
        kl = key.strip().lower()
        v = val.strip()
        if kl.startswith("file"):
            files[kl[4:]] = v
        elif kl.startswith("title"):
            titles[kl[5:]] = v
    stations: list[RadioStation] = []
    seen_urls: set[str] = set()
    def order(k: str) -> tuple[int, str]:
        # ASCII digits only: "²".isdigit() is True but int("²") fails; long keys exceed int limits
        return (int(k) if k.isascii() and k.isdigit() and len(k) <= 9 else 10**9, k)

    for idx in sorted(files.keys(), key=order):
        url = files[idx]
        if not is_safe_stream_url(url) or url in seen_urls:
            continue
        seen_urls.add(url)
        st = create_custom_station(name=titles.get(idx) or url, stream_url=url)
        if st is not None:
            stations.append(st)
            if len(stations) >= MAX_PLAYLIST_ENTRIES:
                break
    return stations


def parse_json_favorites(text: str) -> list[RadioStation]:
    try:
        decoded = json.loads(text)
    except (ValueError, RecursionError):
        return []
    entries = decoded.get("favorites") if isinstance(decoded, dict) else decoded
    if not isinstance(entries, list):
        return []
    stations: list[RadioStation] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        st = RadioStation.from_api_dict(item)
        if st is not None and st.uuid not in seen:
            seen.add(st.uuid)
            stations.append(st)
            if len(stations) >= MAX_PLAYLIST_ENTRIES:
                break
    return stations


def parse_playlist_text(text: str, *, filename: str = "") -> list[RadioStation]:
    """Auto-detect and parse JSON, PLS, or M3U radio playlist text safely."""
    stripped = text.lstrip()
    ext = Path(filename).suffix.lower()
    if ext == ".json" or stripped.startswith("[") or stripped.startswith("{"):
        parsed = parse_json_favorites(text)
        if parsed:
            return parsed
    if ext == ".pls" or stripped.lower().startswith("[playlist]"):
        return parse_pls(text)
    return parse_m3u(text)


def import_playlist_file(path: Path) -> list[RadioStation]:
    """Safely read a regular non-symlink playlist file up to 512 KiB and parse stations."""
    data = read_regular_nofollow(path, max_bytes=MAX_PLAYLIST_BYTES)
    if data is None:
        return []
    return parse_playlist_text(data.decode("utf-8", "replace"), filename=path.name)


def format_m3u(stations: list[RadioStation]) -> str:
    lines = ["#EXTM3U"]
    for st in stations:
        if not is_safe_stream_url(st.stream_url):
            continue
        clean_title = sanitize_text(st.display_name, 140).replace("\n", " ").replace("\r", " ")
        lines.append(f"#EXTINF:-1,{clean_title}")
        lines.append(st.stream_url)
    return "\n".join(lines) + "\n"


def export_m3u_file(path: Path, stations: list[RadioStation]) -> None:
    atomic_write_bytes(path, format_m3u(stations).encode("utf-8"), mode=0o600)


def export_json_file(path: Path, stations: list[RadioStation]) -> None:
    payload = json.dumps([st.to_dict() for st in stations], ensure_ascii=False, indent=2) + "\n"
    atomic_write_bytes(path, payload.encode("utf-8"), mode=0o600)


def _safe_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula prefixes (=, +, -, @, tab, CR) on CSV export."""
    cleaned = sanitize_text(value, 240)
    if cleaned and cleaned[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + cleaned
    return cleaned


def export_songs_csv(path: Path, entries: list[SongLogEntry]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Time (UTC)", "Song", "Station"])
    for e in entries:
        ts = (
            datetime.datetime.fromtimestamp(e.heard_at, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if e.heard_at > 0
            else ""
        )
        writer.writerow([ts, _safe_csv_cell(e.title), _safe_csv_cell(e.station_name)])
    atomic_write_bytes(path, buf.getvalue().encode("utf-8"), mode=0o600)


def lookup_song_url(provider: str, query: str) -> str:
    """Build a strictly allowlisted HTTPS lookup URL for a heard song title."""
    q = urllib.parse.quote(sanitize_text(query, 180), safe="")
    if not q:
        return ""
    if provider == "musicbrainz":
        return f"https://musicbrainz.org/search?type=recording&query={q}"
    if provider == "youtube_music":
        return f"https://music.youtube.com/search?q={q}"
    if provider == "spotify":
        return f"https://open.spotify.com/search/{q}"
    return ""


def maprisma_radio_favorites_path() -> Path:
    """Standard Maprisma Radio favorites file path for cross-app import."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg and os.path.isabs(xdg) else (Path.home() / ".config")
    return base / "maprisma-radio" / "favorites.json"


def load_maprisma_radio_favorites(path: Path | None = None) -> list[RadioStation]:
    target = path or maprisma_radio_favorites_path()
    raw = read_json_file(target, max_bytes=MAX_PLAYLIST_BYTES)
    if raw is None:
        return []
    entries = raw.get("favorites") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    out: list[RadioStation] = []
    seen: set[str] = set()
    for item in entries:
        st = RadioStation.from_api_dict(item)
        if st is not None and st.uuid not in seen:
            seen.add(st.uuid)
            out.append(st)
    return out
