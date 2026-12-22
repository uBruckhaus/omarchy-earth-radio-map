"""Persistent user stores: Favorites, Recently Played History, Settings, and Last Station."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .map_skins import VALID_SKIN_IDS
from .paths import atomic_write_json, config_dir, read_json_file
from .station import RadioStation, finite_float, is_safe_stream_url, sanitize_text
from .topic_search import AudioContribution

VALID_APP_SKINS = ("native", "synthwave", "cozy", "terminal", "disco", "zen")
VALID_WIDGET_SKINS = ("follow",) + VALID_APP_SKINS
VALID_WIDGET_CORNERS = ("follow", "pill", "rounded", "slight", "square")
VALID_WIDGET_BACKGROUNDS = (
    "none",
    "aurora",
    "mesh",
    "synthwave_grid",
    "crt_wave",
    "rain",
    "vinyl_waves",
    "confetti_bubbles",
    "starfield_warp",
    "prism_bars",
)
VALID_WIDGET_BG_COLORS = (
    "rainbow",
    "neon_pop",
    "sunset",
    "ocean",
    "candy",
    "cyber",
    "theme",
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "language": "auto",
    "appearance": "system",     # system | dark | light
    "app_skin": "native",       # native | synthwave | cozy | terminal | disco | zen
    "corners": "windows",       # windows | slight | rounded | square
    "skin": "auto",             # auto | dark | osm | light | satellite | hybrid | terrain
    "show_borders": True,
    "auto_rotate": True,
    "day_night": True,
    "volume": 75,
    "muted": False,
    "last_view": "atlas",
    "favorites_open": True,
    "drawer_open": True,
    "start_small_view": False,
    "default_view": "full",      # full | widget | small
    "hide_map": False,
    "screenshots": True,
    "window_size": [1260, 780],
    "widget_size": [380, 520],
    "widget_animations": True,
    "widget_background": "none",
    "widget_background_color": "rainbow",
    "widget_skin": "follow",
    "widget_corners": "follow",
    # Side column widths in pixels; 0 = default (each column a third of the window)
    "left_width": 0,
    "right_width": 0,
    # Ask AI settings (ai_enabled: None = automatic, True = always on, False = off)
    "ai_enabled": None,
    "ai_helper": "",
    "ai_token_hint": True,
    "ai_share_favorites": False,
    "ai_share_favorites_helper": "",
    "ai_typed_only": False,
    # Programme dialog: a "Start at this time" start stops when the programme ends
    "programme_stop_at_end": False,
    # Music streaming MPRIS bridge
    "mpris_bridge": True,
}

COLUMN_WIDTH_KEYS = ("left_width", "right_width")


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (config_dir() / "settings.json")
        self._data: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.load()

    def load(self) -> dict[str, Any]:
        raw = read_json_file(self._path)
        merged = dict(DEFAULT_SETTINGS)
        if isinstance(raw, dict):
            for key, default in DEFAULT_SETTINGS.items():
                val = raw.get(key)
                if val is None:
                    continue
                if key == "default_view":
                    if isinstance(val, str) and val in ("full", "widget", "small"):
                        merged[key] = val
                elif key == "app_skin":
                    if isinstance(val, str) and val in VALID_APP_SKINS:
                        merged[key] = val
                elif key == "widget_skin":
                    if isinstance(val, str) and val in VALID_WIDGET_SKINS:
                        merged[key] = val
                elif key == "widget_corners":
                    if isinstance(val, str) and val in VALID_WIDGET_CORNERS:
                        merged[key] = val
                elif key == "widget_background":
                    if isinstance(val, str) and val in VALID_WIDGET_BACKGROUNDS:
                        merged[key] = val
                elif key == "widget_background_color":
                    if isinstance(val, str) and val in VALID_WIDGET_BG_COLORS:
                        merged[key] = val
                elif key == "skin":
                    if isinstance(val, str) and (val == "auto" or val in VALID_SKIN_IDS):
                        merged[key] = val
                elif key == "volume":
                    vol = None if isinstance(val, str) else finite_float(val)   # Infinity/NaN/1e400 safe
                    if vol is not None:
                        merged[key] = max(0, min(100, int(vol)))
                elif key == "window_size":
                    if isinstance(val, list) and len(val) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in val):
                        merged[key] = [max(560, min(3840, val[0])), max(420, min(2160, val[1]))]
                elif key == "widget_size":
                    if isinstance(val, list) and len(val) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in val):
                        merged[key] = [max(300, min(3840, val[0])), max(110, min(2160, val[1]))]
                elif key in COLUMN_WIDTH_KEYS:
                    if isinstance(val, int) and not isinstance(val, bool):
                        merged[key] = max(0, min(3840, val))
                elif key == "ai_enabled":
                    if isinstance(val, bool):
                        merged[key] = val
                elif key in ("ai_helper", "ai_share_favorites_helper"):
                    if isinstance(val, str):
                        # 200: a consent key <id>|127.0.0.1:<port>|approved with a 128-character model
                        # name must survive a reload whole (cut, it would never match again)
                        merged[key] = sanitize_text(val, 200)
                elif isinstance(default, bool):
                    if isinstance(val, bool):
                        merged[key] = val
                elif isinstance(default, str):
                    if isinstance(val, str):
                        merged[key] = val
            if raw.get("default_view") is None and raw.get("start_small_view") is True:
                merged["default_view"] = "small"
        self._data = merged
        return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, DEFAULT_SETTINGS.get(key, default))

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value
        self.save()

    def update(self, values: dict[str, Any]) -> None:
        self._data.update(values)
        self.save()

    def save(self) -> None:
        try:
            atomic_write_json(self._path, self._data, mode=0o600)
        except OSError:
            pass


MAX_FAVORITES = 2000  # imports stop here; the favorites file stays far below its read cap


class FavoritesStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (config_dir() / "favorites.json")
        self._items: list[RadioStation] = []
        self.load()

    @property
    def items(self) -> list[RadioStation]:
        return list(self._items)

    def load(self) -> list[RadioStation]:
        raw = read_json_file(self._path)
        out: list[RadioStation] = []
        seen: set[str] = set()
        if isinstance(raw, list):
            for entry in raw:
                st = RadioStation.from_api_dict(entry)
                if st is not None and st.uuid not in seen:
                    seen.add(st.uuid)
                    out.append(st)
        self._items = out
        return list(self._items)

    def save(self) -> None:
        try:
            atomic_write_json(self._path, [st.to_dict() for st in self._items], mode=0o600)
        except OSError:
            pass

    def is_favorite(self, uuid: str) -> bool:
        return any(st.uuid == uuid for st in self._items)

    def toggle(self, station: RadioStation) -> bool:
        """Toggle station favorite status. Returns True if now favorited."""
        for idx, st in enumerate(self._items):
            if st.uuid == station.uuid:
                self._items.pop(idx)
                self.save()
                return False
        self._items.append(station)
        self.save()
        return True

    def add(self, station: RadioStation, index: int | None = None) -> None:
        if self.is_favorite(station.uuid):
            return
        if index is None or index < 0 or index > len(self._items):
            self._items.append(station)
        else:
            self._items.insert(index, station)
        self.save()

    def remove(self, uuid: str) -> tuple[int, RadioStation] | None:
        for idx, st in enumerate(self._items):
            if st.uuid == uuid:
                removed = self._items.pop(idx)
                self.save()
                return (idx, removed)
        return None

    def rename(self, uuid: str, nickname: str) -> bool:
        for idx, st in enumerate(self._items):
            if st.uuid == uuid:
                self._items[idx] = st.with_custom_name(nickname)
                self.save()
                return True
        return False

    def set_group(self, uuid: str, group: str) -> bool:
        for idx, st in enumerate(self._items):
            if st.uuid == uuid:
                self._items[idx] = st.with_group(group)
                self.save()
                return True
        return False

    @property
    def groups(self) -> list[str]:
        seen: list[str] = []
        for st in self._items:
            if st.group and st.group not in seen:
                seen.append(st.group)
        return seen

    def import_stations(self, stations: list[RadioStation]) -> int:
        """Add stations not already present (by UUID or stream URL). Returns count added."""
        seen_uuids = {st.uuid for st in self._items}
        seen_urls = {st.stream_url for st in self._items}
        added = 0
        for st in stations:
            if len(self._items) >= MAX_FAVORITES:
                break
            if st.uuid in seen_uuids or st.stream_url in seen_urls:
                continue
            self._items.append(st)
            seen_uuids.add(st.uuid)
            seen_urls.add(st.stream_url)
            added += 1
        if added:
            self.save()
        return added

    def move(self, from_index: int, to_index: int) -> bool:
        n = len(self._items)
        if not (0 <= from_index < n and 0 <= to_index < n) or from_index == to_index:
            return False
        item = self._items.pop(from_index)
        self._items.insert(to_index, item)
        self.save()
        return True

    def get(self, uuid: str) -> RadioStation | None:
        for st in self._items:
            if st.uuid == uuid:
                return st
        return None

    def slot(self, number_1_to_9: int) -> RadioStation | None:
        idx = number_1_to_9 - 1
        if 0 <= idx < len(self._items):
            return self._items[idx]
        return None


@dataclass(frozen=True)
class HistoryEntry:
    station: RadioStation
    last_title: str = ""
    played_at: int = 0


MAX_HISTORY_ITEMS = 25


class HistoryStore:
    """Persisted Recently Played station history (newest first, max 25 items)."""

    def __init__(self, path: Path | None = None, *, max_items: int = MAX_HISTORY_ITEMS) -> None:
        self._path = path or (config_dir() / "history.json")
        self._max_items = max(1, int(max_items))
        self._items: list[HistoryEntry] = []
        self.load()

    @property
    def items(self) -> list[HistoryEntry]:
        return list(self._items)

    def load(self) -> list[HistoryEntry]:
        raw = read_json_file(self._path)
        out: list[HistoryEntry] = []
        seen: set[str] = set()
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                st_dict = entry.get("station") if isinstance(entry.get("station"), dict) else entry
                st = RadioStation.from_api_dict(st_dict)
                if st is None or st.uuid in seen:
                    continue
                seen.add(st.uuid)
                last_title = sanitize_text(entry.get("last_title") or "", 180)
                raw_ts = entry.get("played_at")
                ts = None if isinstance(raw_ts, str) else finite_float(raw_ts)  # 309-digit int: no OverflowError
                if ts is not None:
                    played_at = max(0, min(int(ts), 253402300799))  # up to year 9999
                else:
                    played_at = 0
                out.append(HistoryEntry(station=st, last_title=last_title, played_at=played_at))
                if len(out) >= self._max_items:
                    break
        self._items = out
        return list(self._items)

    def save(self) -> None:
        payload = [
            {
                "station": e.station.to_dict(),
                "last_title": e.last_title,
                "played_at": e.played_at,
            }
            for e in self._items
        ]
        try:
            atomic_write_json(self._path, payload, mode=0o600)
        except OSError:
            pass

    def record(self, station: RadioStation, *, last_title: str = "") -> None:
        prev_title = ""
        for idx, existing in enumerate(self._items):
            if existing.station.uuid == station.uuid:
                prev_title = existing.last_title
                self._items.pop(idx)
                break
        entry = HistoryEntry(
            station=station,
            last_title=sanitize_text(last_title, 180) or prev_title,
            played_at=int(time.time()),
        )
        self._items.insert(0, entry)
        if len(self._items) > self._max_items:
            self._items = self._items[: self._max_items]
        self.save()

    def update_track(self, uuid: str, title: str) -> bool:
        cleaned = sanitize_text(title, 180)
        if not cleaned:
            return False
        for idx, existing in enumerate(self._items):
            if existing.station.uuid == uuid:
                if existing.last_title == cleaned:
                    return False
                self._items[idx] = HistoryEntry(
                    station=existing.station,
                    last_title=cleaned,
                    played_at=existing.played_at,
                )
                self.save()
                return True
        return False

    def rename_station(self, uuid: str, nickname: str) -> bool:
        for idx, existing in enumerate(self._items):
            if existing.station.uuid == uuid:
                self._items[idx] = HistoryEntry(
                    station=existing.station.with_custom_name(nickname),
                    last_title=existing.last_title,
                    played_at=existing.played_at,
                )
                self.save()
                return True
        return False

    def clear(self) -> None:
        self._items = []
        self.save()


@dataclass(frozen=True)
class SongLogEntry:
    title: str
    station_name: str
    station_uuid: str
    heard_at: int = 0
    stream_url: str = ""


MAX_SONG_LOG_ITEMS = 200


class SongLogStore:
    """Persisted 'Songs I Heard' discovery log (newest first, max 200 distinct entries)."""

    def __init__(self, path: Path | None = None, *, max_items: int = MAX_SONG_LOG_ITEMS) -> None:
        self._path = path or (config_dir() / "songs.json")
        self._max_items = max(1, int(max_items))
        self._items: list[SongLogEntry] = []
        self.load()

    @property
    def items(self) -> list[SongLogEntry]:
        return list(self._items)

    def load(self) -> list[SongLogEntry]:
        raw = read_json_file(self._path)
        out: list[SongLogEntry] = []
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                title = sanitize_text(entry.get("title") or "", 180)
                if not title:
                    continue
                st_name = sanitize_text(entry.get("station_name") or "", 140)
                st_uuid = sanitize_text(entry.get("station_uuid") or "", 128)
                raw_url = str(entry.get("stream_url") or "").strip()
                st_url = raw_url if is_safe_stream_url(raw_url) else ""
                raw_ts = entry.get("heard_at")
                ts = None if isinstance(raw_ts, str) else finite_float(raw_ts)  # 309-digit int: no OverflowError
                if ts is not None:
                    heard_at = max(0, min(int(ts), 253402300799))  # up to year 9999
                else:
                    heard_at = 0
                out.append(
                    SongLogEntry(
                        title=title,
                        station_name=st_name,
                        station_uuid=st_uuid,
                        heard_at=heard_at,
                        stream_url=st_url,
                    )
                )
                if len(out) >= self._max_items:
                    break
        self._items = out
        return list(self._items)

    def save(self) -> None:
        payload = [
            {
                "title": e.title,
                "station_name": e.station_name,
                "station_uuid": e.station_uuid,
                "heard_at": e.heard_at,
                "stream_url": e.stream_url,
            }
            for e in self._items
        ]
        try:
            atomic_write_json(self._path, payload, mode=0o600)
        except OSError:
            pass

    def record(self, station: RadioStation, title: str) -> bool:
        cleaned = sanitize_text(title, 180)
        if not cleaned or cleaned.lower() == station.display_name.lower():
            return False
        st_url = station.stream_url if is_safe_stream_url(station.stream_url) else ""
        if (
            self._items
            and self._items[0].title == cleaned
            and self._items[0].station_uuid == station.uuid
            and self._items[0].stream_url == st_url
        ):
            return False
        # Deduplicate identical song+station+stream further down the log by bumping to top
        for idx, existing in enumerate(self._items):
            if existing.title == cleaned and existing.station_uuid == station.uuid and existing.stream_url == st_url:
                self._items.pop(idx)
                break
        self._items.insert(
            0,
            SongLogEntry(
                title=cleaned,
                station_name=station.display_name,
                station_uuid=station.uuid,
                heard_at=int(time.time()),
                stream_url=st_url,
            ),
        )
        if len(self._items) > self._max_items:
            self._items = self._items[: self._max_items]
        self.save()
        return True

    def clear(self) -> None:
        self._items = []
        self.save()


class LastStationStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (config_dir() / "last_station.json")

    def load(self) -> RadioStation | None:
        raw = read_json_file(self._path)
        if isinstance(raw, dict):
            return RadioStation.from_api_dict(raw)
        return None

    def save(self, station: RadioStation) -> None:
        try:
            atomic_write_json(self._path, station.to_dict(), mode=0o600)
        except OSError:
            pass


MAX_TOPIC_QUEUE_ITEMS = 100


class TopicQueueStore:
    """Persisted watchlist / playback queue for on-demand topic contributions (max 100 items)."""

    def __init__(self, path: Path | None = None, *, max_items: int = MAX_TOPIC_QUEUE_ITEMS) -> None:
        self._path = path or (config_dir() / "topic_queue.json")
        self._max_items = max(1, int(max_items))
        self._items: list[AudioContribution] = []
        self.load()

    @property
    def items(self) -> list[AudioContribution]:
        return list(self._items)

    def load(self) -> list[AudioContribution]:
        raw = read_json_file(self._path)
        out: list[AudioContribution] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        if isinstance(raw, list):
            for entry in raw:
                item = AudioContribution.from_dict(entry)
                if item is None or item.id in seen_ids or item.audio_url in seen_urls:
                    continue
                seen_ids.add(item.id)
                seen_urls.add(item.audio_url)
                out.append(item)
                if len(out) >= self._max_items:
                    break
        self._items = out
        return list(self._items)

    def save(self) -> None:
        try:
            atomic_write_json(
                self._path, [item.to_dict() for item in self._items], mode=0o600
            )
        except OSError:
            pass

    def contains(self, item_id: str) -> bool:
        return any(item.id == item_id for item in self._items)

    def add(self, item: AudioContribution) -> bool:
        """Append contribution if not already queued. Returns True if added."""
        if self.contains(item.id) or any(x.audio_url == item.audio_url for x in self._items):
            return False
        if len(self._items) >= self._max_items:
            self._items = self._items[-(self._max_items - 1) :] if self._max_items > 1 else []
        self._items.append(item)
        self.save()
        return True

    def remove(self, item_id: str) -> AudioContribution | None:
        for idx, item in enumerate(self._items):
            if item.id == item_id:
                removed = self._items.pop(idx)
                self.save()
                return removed
        return None

    def next_after(self, item_id: str) -> AudioContribution | None:
        for idx, item in enumerate(self._items):
            if item.id == item_id:
                if idx + 1 < len(self._items):
                    return self._items[idx + 1]
                return None
        return None

    def previous_before(self, item_id: str) -> AudioContribution | None:
        for idx, item in enumerate(self._items):
            if item.id == item_id:
                if idx > 0:
                    return self._items[idx - 1]
                return None
        return None

    def move(self, old_index: int, new_index: int) -> bool:
        """Move item from old_index to new_index. Returns True if queue changed."""
        if (
            old_index < 0
            or old_index >= len(self._items)
            or new_index < 0
            or new_index >= len(self._items)
            or old_index == new_index
        ):
            return False
        moved = self._items.pop(old_index)
        self._items.insert(new_index, moved)
        self.save()
        return True

    def clear_with_snapshot(self) -> list[AudioContribution]:
        """Clear queue and return a snapshot for Undo."""
        snapshot = list(self._items)
        if snapshot:
            self._items = []
            self.save()
        return snapshot

    def restore_all(self, items: list[AudioContribution]) -> None:
        """Restore snapshot items while preserving any items added after Clear.

        When the merged queue exceeds ``_max_items``, all currently queued
        (newly added) entries are preserved and snapshot items fill the
        remaining slots in their original order.
        """
        existing = list(self._items)
        existing_ids = {it.id for it in existing}
        existing_urls = {it.audio_url for it in existing}

        # Deduplicate newly added entries first so they are never evicted on Undo.
        new_unique: list[AudioContribution] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        for item in existing:
            if item.id in seen_ids or item.audio_url in seen_urls:
                continue
            seen_ids.add(item.id)
            seen_urls.add(item.audio_url)
            new_unique.append(item)
            if len(new_unique) >= self._max_items:
                break

        budget = max(0, self._max_items - len(new_unique))
        restored: list[AudioContribution] = []
        for item in items:
            if len(restored) >= budget:
                break
            if (
                item.id in existing_ids
                or item.audio_url in existing_urls
                or item.id in seen_ids
                or item.audio_url in seen_urls
            ):
                continue
            seen_ids.add(item.id)
            seen_urls.add(item.audio_url)
            restored.append(item)

        self._items = restored + new_unique
        self.save()

    def clear(self) -> None:
        self._items = []
        self.save()
