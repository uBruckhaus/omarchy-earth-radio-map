"""Persistent user stores: Favorites, Settings, and Last Station."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .map_skins import VALID_SKIN_IDS
from .paths import atomic_write_json, config_dir, read_json_file
from .station import RadioStation

DEFAULT_SETTINGS: dict[str, Any] = {
    "language": "auto",
    "appearance": "system",     # system | dark | light
    "corners": "windows",       # windows | slight | rounded | square
    "skin": "auto",             # auto | dark | voyager | osm | light | satellite | hybrid | terrain
    "show_borders": True,
    "auto_rotate": True,
    "volume": 75,
    "muted": False,
    "last_view": "atlas",
    "favorites_open": True,
    "drawer_open": True,
    "screenshots": True,
    "window_size": [1260, 780],
    # Side column widths in pixels; 0 = default (each column a third of the window)
    "left_width": 0,
    "right_width": 0,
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
                if key == "skin":
                    if isinstance(val, str) and (val == "auto" or val in VALID_SKIN_IDS):
                        merged[key] = val
                elif key == "volume":
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        merged[key] = max(0, min(100, int(val)))
                elif key == "window_size":
                    if isinstance(val, list) and len(val) == 2 and all(isinstance(n, int) for n in val):
                        merged[key] = [max(560, min(3840, val[0])), max(420, min(2160, val[1]))]
                elif key in COLUMN_WIDTH_KEYS:
                    if isinstance(val, int) and not isinstance(val, bool):
                        merged[key] = max(0, min(3840, val))
                elif isinstance(default, bool):
                    if isinstance(val, bool):
                        merged[key] = val
                elif isinstance(default, str):
                    if isinstance(val, str):
                        merged[key] = val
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

    def move(self, from_index: int, to_index: int) -> bool:
        n = len(self._items)
        if not (0 <= from_index < n and 0 <= to_index < n) or from_index == to_index:
            return False
        item = self._items.pop(from_index)
        self._items.insert(to_index, item)
        self.save()
        return True

    def slot(self, number_1_to_9: int) -> RadioStation | None:
        idx = number_1_to_9 - 1
        if 0 <= idx < len(self._items):
            return self._items[idx]
        return None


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
