"""Persistent mixed audio playlists (podcast episodes + streaming items).

Shared JSON schema (version 2) with Maprisma Audio Atlas (Flutter):
``playlists.json`` stored atomically with ``0600`` permissions and ``O_NOFOLLOW`` reads.
Supports legacy ``version: 1`` files (loaded with revision 0).
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .paths import atomic_write_json, playlists_file, read_regular_nofollow
from .podcasts import podcast_progress_key
from .station import sanitize_text
from .streaming import StreamingItem, is_safe_streaming_uri
from .topic_search import AudioContribution, is_safe_https_url

MAX_PLAYLISTS = 100
MAX_PLAYLIST_ITEMS = 200
MAX_PLAYLIST_NAME_LEN = 80
MAX_PLAYLISTS_FILE_BYTES = 4 * 1024 * 1024
VALID_ENTRY_KINDS = ("podcast_episode", "streaming")
VALID_SORT_ORDERS = (
    "podcasts_first",
    "streaming_first",
    "shortest_first",
    "longest_first",
    "title_asc",
    "artist_asc",
)


def _clean_name(raw: Any) -> str:
    return sanitize_text(str(raw or ""), MAX_PLAYLIST_NAME_LEN)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _now_sec() -> int:
    return int(time.time())


def _non_neg_int(raw: Any, fallback: int = 0) -> int:
    if isinstance(raw, bool):
        return fallback
    if isinstance(raw, int) and raw >= 0:
        return raw
    if isinstance(raw, float) and raw >= 0 and raw == raw and raw != float("inf"):
        return int(raw)
    return fallback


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

    def with_fresh_id(self, *, added_at: int | None = None) -> "AudioPlaylistEntry":
        return AudioPlaylistEntry(
            id=_new_id("ent"),
            kind=self.kind,
            added_at=added_at if added_at is not None else self.added_at,
            contribution=self.contribution,
            streaming=self.streaming,
        )

    @property
    def is_valid(self) -> bool:
        if self.kind == "podcast_episode":
            return self.contribution is not None and is_safe_https_url(self.contribution.audio_url)
        if self.kind == "streaming":
            return self.streaming is not None and is_safe_streaming_uri(self.streaming.uri)
        return False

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
        added_at = _non_neg_int(raw.get("added_at", 0))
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
    revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": int(max(0, self.created_at)),
            "updated_at": int(max(0, self.updated_at)),
            "revision": int(max(0, self.revision)),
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
        created_at = _non_neg_int(raw.get("created_at", 0))
        updated_at = _non_neg_int(raw.get("updated_at", created_at), fallback=created_at)
        revision = _non_neg_int(raw.get("revision", 0))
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
            revision=revision,
        )


@dataclass(frozen=True)
class PlaylistUndoToken:
    operation: str  # create|duplicate|add|rename|delete|remove|clear|sort|move
    playlist_id: str
    expected_post_revision: int
    expected_store_revision: int
    description: str
    previous_playlist: AudioPlaylist | None = None
    previous_index: int | None = None


@dataclass(frozen=True)
class PlaylistCommandResult:
    ok: bool
    error_code: str = ""
    message: str = ""
    playlist_id: str | None = None
    affected_count: int = 0
    skipped_duplicates: int = 0
    skipped_capacity: int = 0
    new_revision: int = 0
    undo_token: PlaylistUndoToken | None = None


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
        self._store_revision: int = 0
        self._lock = threading.RLock()
        self.last_error: str | None = None

    @property
    def playlists(self) -> list[AudioPlaylist]:
        with self._lock:
            return list(self._playlists)

    @property
    def store_revision(self) -> int:
        with self._lock:
            return self._store_revision

    def __len__(self) -> int:
        with self._lock:
            return len(self._playlists)

    def by_id(self, playlist_id: str) -> AudioPlaylist | None:
        with self._lock:
            for pl in self._playlists:
                if pl.id == playlist_id:
                    return pl
            return None

    def find_by_name(self, name: str) -> list[AudioPlaylist]:
        norm = name.strip().lower()
        if not norm:
            return []
        with self._lock:
            return [pl for pl in self._playlists if pl.name.strip().lower() == norm]

    def contains_key(self, playlist_id: str, dedupe_key: str) -> bool:
        pl = self.by_id(playlist_id)
        if pl is None:
            return False
        return any(e.dedupe_key == dedupe_key for e in pl.items)

    def _read_disk(self) -> tuple[int, list[AudioPlaylist]]:
        raw = read_regular_nofollow(self._path, max_bytes=MAX_PLAYLISTS_FILE_BYTES)
        if raw is None:
            raise ValueError("Could not read playlists file.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ValueError("Playlists file is invalid JSON.") from exc
        if not isinstance(data, (dict, list)):
            raise ValueError("Playlists file has an unexpected structure.")
        rev = _non_neg_int(data.get("storeRevision", data.get("store_revision", 0))) if isinstance(data, dict) else 0
        raw_list = data.get("playlists") if isinstance(data, dict) else data
        loaded: list[AudioPlaylist] = []
        if isinstance(raw_list, list):
            seen: set[str] = set()
            for item in raw_list:
                if len(loaded) >= self._max_playlists:
                    break
                pl = AudioPlaylist.from_dict(item)
                if pl is not None and pl.id not in seen:
                    seen.add(pl.id)
                    if len(pl.items) > self._max_items:
                        pl = replace(pl, items=pl.items[: self._max_items])
                    loaded.append(pl)
        return rev, loaded

    def load(self) -> list[AudioPlaylist]:
        with self._lock:
            if not self._path.exists():
                self.last_error = None
                self._store_revision = 0
                self._playlists = []
                return []
            try:
                rev, loaded = self._read_disk()
            except (OSError, ValueError) as exc:
                self.last_error = str(exc)
                return list(self._playlists)
            self.last_error = None
            self._store_revision = rev
            self._playlists = loaded
            return list(self._playlists)

    def _persist(self, draft: list[AudioPlaylist], store_rev: int) -> bool:
        payload = {
            "version": 2,
            "storeRevision": int(max(0, store_rev)),
            "playlists": [pl.to_dict() for pl in draft],
        }
        try:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > MAX_PLAYLISTS_FILE_BYTES:
                self.last_error = "Playlists exceed 4 MiB limit"
                return False
            atomic_write_json(self._path, payload, mode=0o600)
            self._playlists = draft
            self._store_revision = store_rev
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def save(self) -> bool:
        with self._lock:
            return self._persist(list(self._playlists), self._store_revision)

    def _load_draft(self) -> tuple[int, list[AudioPlaylist]]:
        if self._path.exists():
            rev, disk = self._read_disk()
            return max(rev, self._store_revision), list(disk)
        return self._store_revision, list(self._playlists)

    def create_with_entries(
        self,
        name: str,
        entries: list[AudioPlaylistEntry] | tuple[AudioPlaylistEntry, ...],
    ) -> PlaylistCommandResult:
        cleaned = _clean_name(name)
        if not cleaned:
            return PlaylistCommandResult(ok=False, error_code="invalid_name", message="Playlist name is required.")
        with self._lock:
            try:
                rev, draft = self._load_draft()
            except (OSError, ValueError) as exc:
                self.last_error = str(exc)
                return PlaylistCommandResult(ok=False, error_code="read_failed", message="Could not read playlists file.")
            if len(draft) >= self._max_playlists:
                return PlaylistCommandResult(ok=False, error_code="max_playlists", message="Playlist limit reached.")
            valid_items: list[AudioPlaylistEntry] = []
            seen_ids: set[str] = set()
            seen_keys: set[str] = set()
            skipped = 0
            cap_skipped = 0
            for e in entries:
                if not e.is_valid:
                    continue
                entry = e.with_fresh_id() if e.id in seen_ids else e
                if entry.dedupe_key in seen_keys:
                    skipped += 1
                    continue
                if len(valid_items) >= self._max_items:
                    cap_skipped += 1
                    continue
                seen_ids.add(entry.id)
                seen_keys.add(entry.dedupe_key)
                valid_items.append(entry)
            now = self._clock()
            next_rev = rev + 1
            pl = AudioPlaylist(
                id=_new_id("pl"),
                name=cleaned,
                created_at=now,
                updated_at=now,
                items=tuple(valid_items),
                revision=next_rev,
            )
            draft.append(pl)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=pl.id,
                affected_count=len(valid_items),
                skipped_duplicates=skipped,
                skipped_capacity=cap_skipped,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="create",
                    playlist_id=pl.id,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Create "{pl.name}"',
                ),
            )

    def append_entries(
        self,
        playlist_id: str,
        entries: list[AudioPlaylistEntry] | tuple[AudioPlaylistEntry, ...],
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        with self._lock:
            try:
                rev, draft = self._load_draft()
            except (OSError, ValueError) as exc:
                self.last_error = str(exc)
                return PlaylistCommandResult(ok=False, error_code="read_failed", message="Could not read playlists file.")
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            remaining = self._max_items - len(prev.items)
            if remaining <= 0:
                return PlaylistCommandResult(ok=False, error_code="max_items", message="Playlist is full.")
            seen_ids = {e.id for e in prev.items}
            seen_keys = {e.dedupe_key for e in prev.items}
            added: list[AudioPlaylistEntry] = []
            skipped = 0
            cap_skipped = 0
            for e in entries:
                if not e.is_valid:
                    continue
                if e.dedupe_key in seen_keys:
                    skipped += 1
                    continue
                if len(added) >= remaining:
                    cap_skipped += 1
                    continue
                entry = e.with_fresh_id() if e.id in seen_ids else e
                seen_ids.add(entry.id)
                seen_keys.add(entry.dedupe_key)
                added.append(entry)
            if not added:
                return PlaylistCommandResult(
                    ok=False,
                    error_code="duplicate",
                    message="All selected items are already in this playlist.",
                    playlist_id=prev.id,
                    skipped_duplicates=skipped,
                    skipped_capacity=cap_skipped,
                    new_revision=prev.revision,
                )
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=prev.items + tuple(added))
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=len(added),
                skipped_duplicates=skipped,
                skipped_capacity=cap_skipped,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="add",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Add {len(added)} items to "{prev.name}"',
                ),
            )

    def duplicate_playlist(self, playlist_id: str, new_name: str) -> PlaylistCommandResult:
        cleaned = _clean_name(new_name)
        if not cleaned:
            return PlaylistCommandResult(ok=False, error_code="invalid_name", message="Playlist name is required.")
        with self._lock:
            rev, draft = self._load_draft()
            if len(draft) >= self._max_playlists:
                return PlaylistCommandResult(ok=False, error_code="max_playlists", message="Playlist limit reached.")
            src = next((p for p in draft if p.id == playlist_id), None)
            if src is None:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            now = self._clock()
            next_rev = rev + 1
            copy = AudioPlaylist(
                id=_new_id("pl"),
                name=cleaned,
                created_at=now,
                updated_at=now,
                items=tuple(e.with_fresh_id(added_at=now) for e in src.items),
                revision=next_rev,
            )
            draft.append(copy)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=copy.id,
                affected_count=len(copy.items),
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="duplicate",
                    playlist_id=copy.id,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Duplicate "{src.name}" as "{copy.name}"',
                ),
            )

    def remove_entries_by_ids(
        self,
        playlist_id: str,
        entry_ids: set[str] | frozenset[str],
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        if not entry_ids:
            return PlaylistCommandResult(ok=False, error_code="empty_selection", message="No items selected.")
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            kept = tuple(e for e in prev.items if e.id not in entry_ids)
            removed_count = len(prev.items) - len(kept)
            if removed_count == 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="No matching items found to remove.")
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=kept)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=removed_count,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="remove",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Remove {removed_count} items from "{prev.name}"',
                ),
            )

    def clear_playlist(
        self,
        playlist_id: str,
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            if not prev.items:
                return PlaylistCommandResult(ok=True, playlist_id=prev.id, affected_count=0, new_revision=prev.revision)
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=())
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=len(prev.items),
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="clear",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Clear "{prev.name}"',
                ),
            )

    def create_playlist(self, name: str) -> AudioPlaylist | None:
        res = self.create_with_entries(name, ())
        return self.by_id(res.playlist_id) if res.ok and res.playlist_id else None

    def rename_playlist_checked(
        self,
        playlist_id: str,
        new_name: str,
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        cleaned = _clean_name(new_name)
        if not cleaned:
            return PlaylistCommandResult(ok=False, error_code="invalid_name", message="Playlist name is required.")
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            if prev.name == cleaned:
                return PlaylistCommandResult(ok=True, playlist_id=prev.id, new_revision=prev.revision)
            next_rev = rev + 1
            draft[idx] = replace(prev, name=cleaned, updated_at=self._clock(), revision=next_rev)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=1,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="rename",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Rename "{prev.name}" → "{cleaned}"',
                ),
            )

    def rename_playlist(self, playlist_id: str, new_name: str) -> bool:
        return self.rename_playlist_checked(playlist_id, new_name).ok

    def delete_playlist_checked(
        self,
        playlist_id: str,
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            draft.pop(idx)
            next_rev = rev + 1
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=1,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="delete",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Delete "{prev.name}"',
                ),
            )

    def delete_playlist(self, playlist_id: str) -> tuple[int, AudioPlaylist] | None:
        res = self.delete_playlist_checked(playlist_id)
        if not res.ok or res.undo_token is None or res.undo_token.previous_playlist is None:
            return None
        return (res.undo_token.previous_index or 0, res.undo_token.previous_playlist)

    def restore_playlist(self, playlist: AudioPlaylist, index: int | None = None) -> bool:
        with self._lock:
            rev, draft = self._load_draft()
            if len(draft) >= self._max_playlists:
                return False
            if any(pl.id == playlist.id for pl in draft):
                return False
            pos = len(draft) if index is None else max(0, min(len(draft), index))
            next_rev = rev + 1
            draft.insert(pos, replace(playlist, revision=next_rev))
            return self._persist(draft, next_rev)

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
        return self.append_entries(playlist_id, (entry,)).ok

    def remove_entry(self, playlist_id: str, entry_id: str) -> tuple[int, AudioPlaylistEntry] | None:
        pl = self.by_id(playlist_id)
        if pl is None:
            return None
        for j, entry in enumerate(pl.items):
            if entry.id == entry_id:
                res = self.remove_entries_by_ids(playlist_id, {entry_id})
                return (j, entry) if res.ok else None
        return None

    def insert_entry(self, playlist_id: str, index: int, entry: AudioPlaylistEntry) -> bool:
        if not entry.is_valid:
            return False
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return False
            prev = draft[idx]
            if len(prev.items) >= self._max_items:
                return False
            if any(e.id == entry.id or e.dedupe_key == entry.dedupe_key for e in prev.items):
                return False
            pos = max(0, min(len(prev.items), index))
            next_items = prev.items[:pos] + (entry,) + prev.items[pos:]
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=next_items)
            return self._persist(draft, next_rev)

    def move_entry_checked(
        self,
        playlist_id: str,
        old_index: int,
        new_index: int,
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            n = len(prev.items)
            if not (0 <= old_index < n and 0 <= new_index < n) or old_index == new_index:
                return PlaylistCommandResult(ok=False, error_code="invalid_index", message="Invalid move position.")
            items = list(prev.items)
            moved = items.pop(old_index)
            items.insert(new_index, moved)
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=tuple(items))
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=1,
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="move",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Move "{moved.title}"',
                ),
            )

    def move_entry(self, playlist_id: str, old_index: int, new_index: int) -> bool:
        return self.move_entry_checked(playlist_id, old_index, new_index).ok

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

    def sort_entries_checked(
        self,
        playlist_id: str,
        order: str,
        *,
        expected_revision: int | None = None,
    ) -> PlaylistCommandResult:
        if order not in VALID_SORT_ORDERS:
            return PlaylistCommandResult(ok=False, error_code="invalid_order", message="Unknown sort order.")
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="not_found", message="Playlist not found.")
            prev = draft[idx]
            if expected_revision is not None and prev.revision != expected_revision:
                return PlaylistCommandResult(ok=False, error_code="stale", message="Playlist changed in the meantime.")
            if len(prev.items) < 2:
                return PlaylistCommandResult(
                    ok=False,
                    error_code="unchanged",
                    message="Playlist already has fewer than 2 items.",
                )
            indexed = list(enumerate(prev.items))
            if order == "podcasts_first":
                indexed.sort(key=lambda pair: (0 if pair[1].kind == "podcast_episode" else 1, pair[0]))
            elif order == "streaming_first":
                indexed.sort(key=lambda pair: (0 if pair[1].kind == "streaming" else 1, pair[0]))
            elif order == "shortest_first":
                indexed.sort(key=lambda pair: (pair[1].duration_sec if pair[1].duration_sec > 0 else 10**9, pair[0]))
            elif order == "longest_first":
                indexed.sort(key=lambda pair: (-(pair[1].duration_sec if pair[1].duration_sec > 0 else -1), pair[0]))
            elif order == "title_asc":
                indexed.sort(key=lambda pair: (pair[1].title.strip().lower(), pair[0]))
            elif order == "artist_asc":
                indexed.sort(key=lambda pair: (0 if pair[1].subtitle.strip() else 1, pair[1].subtitle.strip().lower(), pair[0]))
            next_items = tuple(pair[1] for pair in indexed)
            if tuple(e.id for e in next_items) == tuple(e.id for e in prev.items):
                return PlaylistCommandResult(
                    ok=True,
                    error_code="unchanged",
                    playlist_id=prev.id,
                    affected_count=0,
                    new_revision=prev.revision,
                )
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=next_items)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(
                ok=True,
                playlist_id=prev.id,
                affected_count=len(next_items),
                new_revision=next_rev,
                undo_token=PlaylistUndoToken(
                    operation="sort",
                    playlist_id=prev.id,
                    previous_playlist=prev,
                    previous_index=idx,
                    expected_post_revision=next_rev,
                    expected_store_revision=next_rev,
                    description=f'Sort "{prev.name}"',
                ),
            )

    def sort_entries(self, playlist_id: str, order: str) -> list[AudioPlaylistEntry] | None:
        """Sort entries inside a playlist; returns previous snapshot list for Undo."""
        res = self.sort_entries_checked(playlist_id, order)
        if not res.ok or res.undo_token is None or res.undo_token.previous_playlist is None:
            return None
        return list(res.undo_token.previous_playlist.items)

    def replace_entries(self, playlist_id: str, entries: list[AudioPlaylistEntry]) -> bool:
        with self._lock:
            rev, draft = self._load_draft()
            idx = next((i for i, p in enumerate(draft) if p.id == playlist_id), -1)
            if idx < 0:
                return False
            prev = draft[idx]
            capped = tuple(entries[: self._max_items])
            next_rev = rev + 1
            draft[idx] = replace(prev, updated_at=self._clock(), revision=next_rev, items=capped)
            return self._persist(draft, next_rev)

    def undo(self, token: PlaylistUndoToken) -> PlaylistCommandResult:
        with self._lock:
            rev, draft = self._load_draft()
            if token.operation in ("create", "duplicate"):
                idx = next((i for i, p in enumerate(draft) if p.id == token.playlist_id), -1)
                if idx < 0:
                    return PlaylistCommandResult(ok=False, error_code="missing", message="Playlist no longer exists.")
                if draft[idx].revision != token.expected_post_revision:
                    return PlaylistCommandResult(
                        ok=False,
                        error_code="stale",
                        message="Cannot undo: this playlist was changed in the meantime.",
                    )
                removed = draft.pop(idx)
                next_rev = rev + 1
                if not self._persist(draft, next_rev):
                    return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
                return PlaylistCommandResult(ok=True, playlist_id=removed.id, affected_count=1, new_revision=next_rev)

            if token.operation == "delete":
                prev = token.previous_playlist
                if prev is None:
                    return PlaylistCommandResult(ok=False, error_code="invalid_token", message="Cannot undo this action.")
                if any(p.id == token.playlist_id for p in draft) or rev != token.expected_store_revision:
                    return PlaylistCommandResult(
                        ok=False,
                        error_code="stale",
                        message="Cannot undo: playlists were changed in the meantime.",
                    )
                if len(draft) >= self._max_playlists:
                    return PlaylistCommandResult(ok=False, error_code="max_playlists", message="Playlist limit reached.")
                pos = len(draft) if token.previous_index is None else max(0, min(len(draft), token.previous_index))
                next_rev = rev + 1
                draft.insert(pos, replace(prev, revision=next_rev))
                if not self._persist(draft, next_rev):
                    return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
                return PlaylistCommandResult(ok=True, playlist_id=prev.id, affected_count=1, new_revision=next_rev)

            prev = token.previous_playlist
            if prev is None:
                return PlaylistCommandResult(ok=False, error_code="invalid_token", message="Cannot undo this action.")
            idx = next((i for i, p in enumerate(draft) if p.id == token.playlist_id), -1)
            if idx < 0:
                return PlaylistCommandResult(ok=False, error_code="missing", message="Playlist no longer exists.")
            if draft[idx].revision != token.expected_post_revision:
                return PlaylistCommandResult(
                    ok=False,
                    error_code="stale",
                    message="Cannot undo: this playlist was changed in the meantime.",
                )
            next_rev = rev + 1
            draft[idx] = replace(prev, revision=next_rev)
            if not self._persist(draft, next_rev):
                return PlaylistCommandResult(ok=False, error_code="save_failed", message=self.last_error or "Save failed.")
            return PlaylistCommandResult(ok=True, playlist_id=prev.id, affected_count=1, new_revision=next_rev)
