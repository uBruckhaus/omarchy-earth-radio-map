"""Persistent mixed audio playlists (podcast episodes + streaming items).

Shared JSON schema (version 1) with Maprisma Audio Atlas (Flutter):
``playlists.json`` stored atomically with ``0600`` permissions and ``O_NOFOLLOW`` reads.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .paths import atomic_write_json, playlists_file, read_json_file
from .podcasts import podcast_progress_key
from .station import sanitize_text
from .streaming import StreamingItem, is_safe_streaming_uri
from .topic_search import AudioContribution, is_safe_https_url

MAX_PLAYLISTS = 100
MAX_PLAYLIST_ITEMS = 200
MAX_PLAYLIST_NAME_LEN = 80
MAX_PLAYLISTS_FILE_BYTES = 4 * 1024 * 1024
VALID_ENTRY_KINDS = ("podcast_episode", "streaming")


def _clean_name(raw: Any) -> str:
    return sanitize_text(str(raw or ""), MAX_PLAYLIST_NAME_LEN)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _now_sec() -> int:
    return int(time.time())


@dataclass(frozen=True)
class AudioPlaylistEntry:
    id: str
    kind: str  # "podcast_episode" | "streaming"
    added_at: int
    contribution: AudioContribution | None = None
    streaming: StreamingItem | None = None

    @staticmethod
    def from_podcast_episode(
        contribution: AudioContribution,
        *,
        entry_id: str | None = None,
        added_at: int | None = None,
    ) -> "AudioPlaylistEntry":
        return AudioPlaylistEntry(
            id=entry_id or _new_id("ent"),
            kind="podcast_episode",
            added_at=added_at if added_at is not None else _now_sec(),
            contribution=contribution,
        )

    @staticmethod
    def from_streaming(
        item: StreamingItem,
        *,
        entry_id: str | None = None,
        added_at: int | None = None,
    ) -> "AudioPlaylistEntry":
        return AudioPlaylistEntry(
            id=entry_id or _new_id("ent"),
            kind="streaming",
            added_at=added_at if added_at is not None else _now_sec(),
            streaming=item,
        )

    @property
    def title(self) -> str:
        if self.kind == "podcast_episode" and self.contribution is not None:
            return self.contribution.title
        if self.kind == "streaming" and self.streaming is not None:
            return self.streaming.title
        return ""

    @property
    def subtitle(self) -> str:
        if self.kind == "podcast_episode" and self.contribution is not None:
            return self.contribution.show_title or self.contribution.broadcaster
        if self.kind == "streaming" and self.streaming is not None:
            return self.streaming.subtitle
        return ""

    @property
    def duration_sec(self) -> int:
        if self.kind == "podcast_episode" and self.contribution is not None:
            return max(0, int(self.contribution.duration_sec or 0))
        if self.kind == "streaming" and self.streaming is not None:
            return max(0, int(self.streaming.duration_sec or 0))
        return 0

    @property
    def dedupe_key(self) -> str:
        if self.kind == "podcast_episode" and self.contribution is not None:
            return f"podcast:{podcast_progress_key(self.contribution)}"
        if self.kind == "streaming" and self.streaming is not None:
            return f"streaming:{self.streaming.provider}:{self.streaming.kind}:{self.streaming.id}"
        return f"{self.kind}:{self.id}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "added_at": int(max(0, self.added_at)),
        }
        if self.kind == "podcast_episode" and self.contribution is not None:
            out["contribution"] = self.contribution.to_dict()
        elif self.kind == "streaming" and self.streaming is not None:
            out["streaming"] = self.streaming.to_dict()
        return out

    @staticmethod
    def from_dict(raw: Any) -> "AudioPlaylistEntry | None":
        if not isinstance(raw, dict):
            return None
        entry_id = sanitize_text(raw.get("id") or "", 80)
        kind = str(raw.get("kind") or "").strip()
        if not entry_id or kind not in VALID_ENTRY_KINDS:
            return None
        added_raw = raw.get("added_at", 0)
        added_at = int(added_raw) if isinstance(added_raw, (int, float)) and not isinstance(added_raw, bool) and added_raw >= 0 else 0
        if kind == "podcast_episode":
            contrib = AudioContribution.from_dict(raw.get("contribution"))
            if contrib is None or not is_safe_https_url(contrib.audio_url):
                return None
            return AudioPlaylistEntry(
                id=entry_id,
                kind=kind,
                added_at=added_at,
                contribution=contrib,
            )
        stream_item = StreamingItem.from_dict(raw.get("streaming"))
        if stream_item is None or not is_safe_streaming_uri(stream_item.uri):
            return None
        return AudioPlaylistEntry(
            id=entry_id,
            kind=kind,
            added_at=added_at,
            streaming=stream_item,
        )


@dataclass(frozen=True)
class AudioPlaylist:
    id: str
    name: str
    created_at: int
    updated_at: int
    items: tuple[AudioPlaylistEntry, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": int(max(0, self.created_at)),
            "updated_at": int(max(0, self.updated_at)),
            "items": [e.to_dict() for e in self.items],
        }

    @staticmethod
    def from_dict(raw: Any) -> "AudioPlaylist | None":
        if not isinstance(raw, dict):
            return None
        pl_id = sanitize_text(raw.get("id") or "", 80)
        name = _clean_name(raw.get("name"))
        if not pl_id or not name:
            return None
        c_raw = raw.get("created_at", 0)
        u_raw = raw.get("updated_at", c_raw)
        created_at = int(c_raw) if isinstance(c_raw, (int, float)) and not isinstance(c_raw, bool) and c_raw >= 0 else 0
        updated_at = int(u_raw) if isinstance(u_raw, (int, float)) and not isinstance(u_raw, bool) and u_raw >= 0 else created_at
        items: list[AudioPlaylistEntry] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        raw_items = raw.get("items")
        if isinstance(raw_items, list):
            for entry_raw in raw_items:
                if len(items) >= MAX_PLAYLIST_ITEMS:
                    break
                entry = AudioPlaylistEntry.from_dict(entry_raw)
                if entry is not None and entry.id not in seen_ids and entry.dedupe_key not in seen_keys:
                    seen_ids.add(entry.id)
                    seen_keys.add(entry.dedupe_key)
                    items.append(entry)
        return AudioPlaylist(
            id=pl_id,
            name=name,
            created_at=created_at,
            updated_at=updated_at,
            items=tuple(items),
        )


class AudioPlaylistStore:
    """Private 0o600 atomic store for named mixed audio playlists."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_playlists: int = MAX_PLAYLISTS,
        max_items_per_playlist: int = MAX_PLAYLIST_ITEMS,
        clock_sec: Callable[[], int] = _now_sec,
    ) -> None:
        self._path = path or playlists_file()
        self._max_playlists = max_playlists
        self._max_items = max_items_per_playlist
        self._clock = clock_sec
        self._playlists: list[AudioPlaylist] = []
        self.last_error: str | None = None

    @property
    def playlists(self) -> list[AudioPlaylist]:
        return list(self._playlists)

    def __len__(self) -> int:
        return len(self._playlists)

    def by_id(self, playlist_id: str) -> AudioPlaylist | None:
        for pl in self._playlists:
            if pl.id == playlist_id:
                return pl
        return None

    def contains_key(self, playlist_id: str, dedupe_key: str) -> bool:
        pl = self.by_id(playlist_id)
        if pl is None:
            return False
        return any(e.dedupe_key == dedupe_key for e in pl.items)

    def load(self) -> list[AudioPlaylist]:
        self._playlists = []
        self.last_error = None
        data = read_json_file(self._path, max_bytes=MAX_PLAYLISTS_FILE_BYTES)
        raw_list = data.get("playlists") if isinstance(data, dict) else (data if isinstance(data, list) else None)
        if isinstance(raw_list, list):
            seen: set[str] = set()
            for item in raw_list:
                if len(self._playlists) >= self._max_playlists:
                    break
                pl = AudioPlaylist.from_dict(item)
                if pl is not None and pl.id not in seen:
                    seen.add(pl.id)
                    if len(pl.items) > self._max_items:
                        pl = AudioPlaylist(
                            id=pl.id,
                            name=pl.name,
                            created_at=pl.created_at,
                            updated_at=pl.updated_at,
                            items=pl.items[: self._max_items],
                        )
                    self._playlists.append(pl)
        return self.playlists

    def save(self) -> bool:
        payload = {
            "version": 1,
            "playlists": [pl.to_dict() for pl in self._playlists],
        }
        try:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > MAX_PLAYLISTS_FILE_BYTES:
                self.last_error = "Playlists exceed 4 MiB limit"
                return False
            atomic_write_json(self._path, payload, mode=0o600)
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def create_playlist(self, name: str) -> AudioPlaylist | None:
        cleaned = _clean_name(name)
        if not cleaned or len(self._playlists) >= self._max_playlists:
            return None
        now = self._clock()
        pl = AudioPlaylist(id=_new_id("pl"), name=cleaned, created_at=now, updated_at=now)
        self._playlists.append(pl)
        if not self.save():
            self._playlists.pop()
            return None
        return pl

    def rename_playlist(self, playlist_id: str, new_name: str) -> bool:
        cleaned = _clean_name(new_name)
        if not cleaned:
            return False
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                if pl.name == cleaned:
                    return True
                updated = AudioPlaylist(
                    id=pl.id,
                    name=cleaned,
                    created_at=pl.created_at,
                    updated_at=self._clock(),
                    items=pl.items,
                )
                self._playlists[i] = updated
                if not self.save():
                    self._playlists[i] = pl
                    return False
                return True
        return False

    def delete_playlist(self, playlist_id: str) -> tuple[int, AudioPlaylist] | None:
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                removed = self._playlists.pop(i)
                if not self.save():
                    self._playlists.insert(i, removed)
                    return None
                return (i, removed)
        return None

    def restore_playlist(self, playlist: AudioPlaylist, index: int | None = None) -> bool:
        if len(self._playlists) >= self._max_playlists:
            return False
        if any(pl.id == playlist.id for pl in self._playlists):
            return False
        pos = len(self._playlists) if index is None else max(0, min(len(self._playlists), index))
        self._playlists.insert(pos, playlist)
        if not self.save():
            self._playlists.pop(pos)
            return False
        return True

    def add_podcast_episode(self, playlist_id: str, contribution: AudioContribution) -> bool:
        if not is_safe_https_url(contribution.audio_url):
            return False
        return self.add_entry(
            playlist_id,
            AudioPlaylistEntry.from_podcast_episode(contribution, added_at=self._clock()),
        )

    def add_streaming_item(self, playlist_id: str, item: StreamingItem) -> bool:
        if not is_safe_streaming_uri(item.uri):
            return False
        return self.add_entry(
            playlist_id,
            AudioPlaylistEntry.from_streaming(item, added_at=self._clock()),
        )

    def add_entry(self, playlist_id: str, entry: AudioPlaylistEntry) -> bool:
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                if len(pl.items) >= self._max_items:
                    return False
                if any(e.id == entry.id or e.dedupe_key == entry.dedupe_key for e in pl.items):
                    return False
                updated = AudioPlaylist(
                    id=pl.id,
                    name=pl.name,
                    created_at=pl.created_at,
                    updated_at=self._clock(),
                    items=pl.items + (entry,),
                )
                self._playlists[i] = updated
                if not self.save():
                    self._playlists[i] = pl
                    return False
                return True
        return False

    def remove_entry(self, playlist_id: str, entry_id: str) -> tuple[int, AudioPlaylistEntry] | None:
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                for j, entry in enumerate(pl.items):
                    if entry.id == entry_id:
                        next_items = pl.items[:j] + pl.items[j + 1 :]
                        updated = AudioPlaylist(
                            id=pl.id,
                            name=pl.name,
                            created_at=pl.created_at,
                            updated_at=self._clock(),
                            items=next_items,
                        )
                        self._playlists[i] = updated
                        if not self.save():
                            self._playlists[i] = pl
                            return None
                        return (j, entry)
                return None
        return None

    def insert_entry(self, playlist_id: str, index: int, entry: AudioPlaylistEntry) -> bool:
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                if len(pl.items) >= self._max_items:
                    return False
                if any(e.id == entry.id or e.dedupe_key == entry.dedupe_key for e in pl.items):
                    return False
                pos = max(0, min(len(pl.items), index))
                next_items = pl.items[:pos] + (entry,) + pl.items[pos:]
                updated = AudioPlaylist(
                    id=pl.id,
                    name=pl.name,
                    created_at=pl.created_at,
                    updated_at=self._clock(),
                    items=next_items,
                )
                self._playlists[i] = updated
                if not self.save():
                    self._playlists[i] = pl
                    return False
                return True
        return False

    def move_entry(self, playlist_id: str, old_index: int, new_index: int) -> bool:
        for i, pl in enumerate(self._playlists):
            if pl.id == playlist_id:
                n = len(pl.items)
                if not (0 <= old_index < n and 0 <= new_index < n) or old_index == new_index:
                    return False
                items = list(pl.items)
                moved = items.pop(old_index)
                items.insert(new_index, moved)
                updated = AudioPlaylist(
                    id=pl.id,
                    name=pl.name,
                    created_at=pl.created_at,
                    updated_at=self._clock(),
                    items=tuple(items),
                )
                self._playlists[i] = updated
                if not self.save():
                    self._playlists[i] = pl
                    return False
                return True
        return False

    def next_after(self, playlist_id: str, entry_id: str) -> AudioPlaylistEntry | None:
        pl = self.by_id(playlist_id)
        if pl is None:
            return None
        for i, entry in enumerate(pl.items):
            if entry.id == entry_id:
                if i + 1 < len(pl.items):
                    return pl.items[i + 1]
                return None
        return None

    def previous_before(self, playlist_id: str, entry_id: str) -> AudioPlaylistEntry | None:
        pl = self.by_id(playlist_id)
        if pl is None:
            return None
        for i, entry in enumerate(pl.items):
            if entry.id == entry_id:
                if i > 0:
                    return pl.items[i - 1]
                return None
        return None

    def sort_entries(self, playlist_id: str, order: str) -> list[AudioPlaylistEntry] | None:
        """Sort entries inside a playlist; returns previous snapshot list for Undo."""
        for i, pl in enumerate(self._playlists):
            if pl.id != playlist_id:
                continue
            if len(pl.items) < 2:
                return None
            indexed = list(enumerate(pl.items))
            if order == "podcasts_first":
                indexed.sort(key=lambda pair: (0 if pair[1].kind == "podcast_episode" else 1, pair[0]))
            elif order == "streaming_first":
                indexed.sort(key=lambda pair: (0 if pair[1].kind == "streaming" else 1, pair[0]))
            elif order == "shortest_first":
                indexed.sort(key=lambda pair: (pair[1].duration_sec if pair[1].duration_sec > 0 else 10**9, pair[0]))
            elif order == "longest_first":
                indexed.sort(key=lambda pair: (-pair[1].duration_sec, pair[0]))
            else:
                return None
            prev_items = list(pl.items)
            updated = AudioPlaylist(
                id=pl.id,
                name=pl.name,
                created_at=pl.created_at,
                updated_at=self._clock(),
                items=tuple(pair[1] for pair in indexed),
            )
            self._playlists[i] = updated
            if not self.save():
                self._playlists[i] = pl
                return None
            return prev_items
        return None

    def replace_entries(self, playlist_id: str, entries: list[AudioPlaylistEntry]) -> bool:
        for i, pl in enumerate(self._playlists):
            if pl.id != playlist_id:
                continue
            capped = tuple(entries[: self._max_items])
            updated = AudioPlaylist(
                id=pl.id,
                name=pl.name,
                created_at=pl.created_at,
                updated_at=self._clock(),
                items=capped,
            )
            self._playlists[i] = updated
            if not self.save():
                self._playlists[i] = pl
                return False
            return True
        return False
