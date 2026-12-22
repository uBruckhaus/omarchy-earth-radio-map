"""Scheduled station starts: the private ``schedules.json`` store, the recurrence / DST engine, the
dispatcher rules (grace, missed, skipped) and the one systemd user timer that starts the app while it
is closed.

File shape (shared with Maprisma Radio, see README "Scheduled starts")::

    {"version": 1, "paused": false, "updated_at": <epoch>, "entries": [ScheduleEntry.to_dict(), ...]}

Every entry carries ``next_fire_epoch`` (UTC seconds, 0 = nothing pending) so the bar icon never needs a
calendar engine. One-shots store their exact UTC instant; repeats store a wall-clock time that is
recomputed in the current system zone (spring-forward gap -> first valid minute after, fall-back fold ->
first occurrence only).

Public API used by the UI (and later by the programme dialog and Ask AI):
``ScheduleStore.create_entry()``, ``update_entry()``, ``set_enabled()``, ``delete_entry()`` -> undo token,
``restore()``, ``update_if_unchanged()`` / ``delete_if_unchanged()`` / ``revert_if_unchanged()`` /
``restore_many_if_absent()`` (compare-and-write / compare-and-undo, one locked transaction each),
``restore_many()``, ``entries()``, ``pending()``, ``next_pending()``, ``find_programme_entry()``,
``conflicts()``, ``claim_due()`` and ``TimerSync.sync()``.
"""

from __future__ import annotations

import datetime as _dt
import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .i18n import N_
from .paths import atomic_write_bytes, config_dir, plugin_root, read_json_file, read_regular_nofollow
from .station import RadioStation, finite_float, is_safe_stream_url, sanitize_text

SCHEMA_VERSION = 1
KINDS = ("once", "daily", "weekdays", "weekends", "weekly")
REPEAT_KINDS = KINDS[1:]
SOURCES = ("manual", "programme", "ai")
STATUSES = ("", "played", "missed", "error", "skipped")

MAX_FILE_BYTES = 256 * 1024
MAX_ENTRIES = 100
MAX_LABEL = 120
MAX_DURATION_MIN = 720
GRACE_SEC = 600            # an open-ended start may be up to 10 min late
LOOKAHEAD_SEC = 30         # the systemd path takes entries due within the next 30 s
REFIRE_GUARD_SEC = 90      # never fire one entry twice within 90 s
END_MARGIN_SEC = 60        # a programme / duration needs at least one more minute to be worth starting
LOCK_TIMEOUT_SEC = 5.0
MIN_EPOCH = 946684800      # 2000-01-01
MAX_EPOCH = 253402214399   # 9999-12-30 23:59:59 UTC

TIMER_UNIT = "omarchy-earth-radio-map-schedule.timer"
SERVICE_UNIT = "omarchy-earth-radio-map-schedule.service"
TOGGLE_NAME = "earth-radio-map-toggle"

_ID_RE = re.compile(r"^sched-[0-9a-f]{12}$")
_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,3}$")
_SAFE_EXEC_RE = re.compile(r"^/[A-Za-z0-9._/+-]+$")
_UTC = _dt.timezone.utc


class ScheduleError(ValueError):
    """A schedule that cannot be saved; ``code`` is one of: station, past, days, time, full, missing."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


# --------------------------------------------------------------------------- time helpers


def local_zone() -> _dt.tzinfo:
    """The system time zone: ``$TZ`` (IANA name), else ``/etc/localtime``, else the C library's offset."""
    tz_env = (os.environ.get("TZ") or "").strip().lstrip(":")
    if tz_env and _TZ_RE.match(tz_env):
        try:
            return ZoneInfo(tz_env)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    name = _zone_name_from_localtime()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    try:
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle, key="localtime")
    except (OSError, ValueError):
        pass
    return _dt.datetime.now().astimezone().tzinfo or _UTC


def _zone_name_from_localtime() -> str:
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    marker = "zoneinfo/"
    idx = target.rfind(marker)
    if idx < 0:
        return ""
    name = target[idx + len(marker):]
    return name if _TZ_RE.match(name) else ""


def local_zone_name(tz: _dt.tzinfo | None = None) -> str:
    tz = tz or local_zone()
    key = getattr(tz, "key", None)
    if isinstance(key, str) and key != "localtime" and _TZ_RE.match(key):
        return key
    name = (os.environ.get("TZ") or "").strip().lstrip(":") or _zone_name_from_localtime()
    return name if name and _TZ_RE.match(name) else "UTC"


def clamp_epoch(value: Any) -> int:
    """An untrusted JSON number as an epoch inside [0, MAX_EPOCH] (bool / NaN / huge -> 0)."""
    f = finite_float(value) if not isinstance(value, str) else None
    if f is None or f <= 0:
        return 0
    return int(min(f, MAX_EPOCH))


def format_utc(epoch: int) -> str:
    return _dt.datetime.fromtimestamp(int(epoch), _UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: Any) -> int:
    """Strict ``YYYY-MM-DDTHH:MM:SSZ`` -> epoch seconds, 0 when malformed or out of range."""
    if not isinstance(text, str) or len(text) != 20:
        return 0
    m = _ISO_RE.match(text)
    if not m:
        return 0
    try:
        dt = _dt.datetime(*(int(g) for g in m.groups()), tzinfo=_UTC)
    except ValueError:
        return 0
    epoch = int(dt.timestamp())
    return epoch if MIN_EPOCH <= epoch <= MAX_EPOCH else 0


def parse_hhmm(text: Any) -> tuple[int, int] | None:
    if not isinstance(text, str):
        return None
    m = _HHMM_RE.match(text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def resolve_local(date: _dt.date, hour: int, minute: int, tz: _dt.tzinfo) -> int:
    """Epoch of the wall-clock time ``date hour:minute`` in ``tz``.

    A time inside a spring-forward gap moves to the first valid minute after it; an ambiguous time in a
    fall-back fold is its FIRST occurrence (fold=0)."""
    naive = _dt.datetime(date.year, date.month, date.day, hour, minute)
    for shift in range(0, 24 * 60 + 1):
        cand = naive + _dt.timedelta(minutes=shift)
        aware = cand.replace(tzinfo=tz, fold=0)
        back = aware.astimezone(_UTC).astimezone(tz).replace(tzinfo=None)
        if back == cand:
            return int(aware.timestamp())
    return int(naive.replace(tzinfo=tz).timestamp())


def kind_days(kind: str, days: tuple[int, ...] = ()) -> frozenset[int]:
    if kind == "daily":
        return frozenset(range(1, 8))
    if kind == "weekdays":
        return frozenset(range(1, 6))
    if kind == "weekends":
        return frozenset((6, 7))
    if kind == "weekly":
        return frozenset(d for d in days if 1 <= d <= 7)
    return frozenset()


# --------------------------------------------------------------------------- model


@dataclass(frozen=True)
class Recurrence:
    kind: str = "once"
    start_at: int = 0                     # once: exact UTC instant (authoritative)
    local_time: str = ""                  # repeats: "HH:MM" wall clock
    days_of_week: tuple[int, ...] = ()    # weekly: ISO 1=Mon .. 7=Sun
    timezone: str = ""                    # IANA zone at creation (informational)

    @classmethod
    def once(cls, start_at: int, tz: _dt.tzinfo | None = None) -> Recurrence:
        tz = tz or local_zone()
        local = _dt.datetime.fromtimestamp(int(start_at), tz)
        return cls("once", int(start_at), local.strftime("%H:%M"), (), local_zone_name(tz))

    @classmethod
    def repeating(cls, kind: str, local_time: str, days: tuple[int, ...] | list[int] = (),
                  tz: _dt.tzinfo | None = None) -> Recurrence:
        clean_days = tuple(sorted({int(d) for d in days if isinstance(d, int) and 1 <= d <= 7})) if kind == "weekly" else ()
        return cls(kind, 0, local_time, clean_days, local_zone_name(tz))

    @property
    def is_repeating(self) -> bool:
        return self.kind in REPEAT_KINDS

    def validate(self) -> None:
        if self.kind not in KINDS:
            raise ScheduleError("time", "unknown repeat kind")
        if self.kind == "once":
            if not (MIN_EPOCH <= self.start_at <= MAX_EPOCH):
                raise ScheduleError("time", "missing start time")
            return
        if parse_hhmm(self.local_time) is None:
            raise ScheduleError("time", "bad local time")
        if self.kind == "weekly" and not kind_days("weekly", self.days_of_week):
            raise ScheduleError("days", "no day chosen")

    def next_after(self, after: int, tz: _dt.tzinfo | None = None) -> int:
        """The first occurrence strictly after ``after`` (repeats) or ``start_at`` (once); 0 = none."""
        if self.kind == "once":
            return self.start_at
        hm = parse_hhmm(self.local_time)
        days = kind_days(self.kind, self.days_of_week)
        if hm is None or not days:
            return 0
        tz = tz or local_zone()
        base = _dt.datetime.fromtimestamp(max(0, int(after)), tz).date()
        for offset in range(-1, 9):
            day = base + _dt.timedelta(days=offset)
            if day.isoweekday() not in days:
                continue
            epoch = resolve_local(day, hm[0], hm[1], tz)
            if epoch > after:
                return epoch
        return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start_at": format_utc(self.start_at) if self.kind == "once" and self.start_at else "",
            "local_time": self.local_time,
            "days_of_week": list(self.days_of_week),
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Recurrence | None:
        if not isinstance(raw, dict):
            return None
        kind = raw.get("kind")
        if kind not in KINDS:
            return None
        tz_name = raw.get("timezone")
        tz_name = tz_name if isinstance(tz_name, str) and len(tz_name) <= 64 and _TZ_RE.match(tz_name) else ""
        local_time = raw.get("local_time") if parse_hhmm(raw.get("local_time")) else ""
        if kind == "once":
            start = parse_utc(raw.get("start_at"))
            if not start:
                return None
            return cls("once", start, local_time, (), tz_name)
        if not local_time:
            return None
        days: tuple[int, ...] = ()
        if kind == "weekly":
            raw_days = raw.get("days_of_week")
            if not isinstance(raw_days, list):
                return None
            days = tuple(sorted({d for d in raw_days[:7] if isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 7}))
            if not days:
                return None
        return cls(kind, 0, local_time, days, tz_name)


@dataclass(frozen=True)
class ProgrammeRef:
    provider: str
    id: str
    title: str
    start_at: int
    end_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "id": self.id,
            "title": self.title,
            "start_at": format_utc(self.start_at),
            "end_at": format_utc(self.end_at),
        }

    @classmethod
    def create(cls, *, provider: str, id: str, title: str, start_at: int, end_at: int) -> ProgrammeRef | None:
        prov = sanitize_text(provider, 40)
        pid = sanitize_text(id, 200)
        start, end = int(start_at), int(end_at)
        if not prov or not pid or not (MIN_EPOCH <= start < end <= MAX_EPOCH):
            return None
        return cls(prov, pid, sanitize_text(title, 200), start, end)

    @classmethod
    def from_dict(cls, raw: Any) -> ProgrammeRef | None:
        if not isinstance(raw, dict):
            return None
        return cls.create(
            provider=raw.get("provider") if isinstance(raw.get("provider"), str) else "",
            id=raw.get("id") if isinstance(raw.get("id"), str) else "",
            title=raw.get("title") if isinstance(raw.get("title"), str) else "",
            start_at=parse_utc(raw.get("start_at")),
            end_at=parse_utc(raw.get("end_at")),
        )


def new_entry_id() -> str:
    return "sched-" + secrets.token_hex(6)


def station_from_snapshot(raw: Any) -> RadioStation | None:
    """Re-validates a stored station snapshot (safe stream URL, sanitized text); live stations only."""
    if not isinstance(raw, dict):
        return None
    st = RadioStation.from_api_dict(raw)
    if st is None or st.is_on_demand or not is_safe_stream_url(st.stream_url):
        return None
    return st


@dataclass
class ScheduleEntry:
    id: str
    station: RadioStation
    recurrence: Recurrence
    enabled: bool = True
    source: str = "manual"
    label: str = ""
    duration_min: int = 0
    programme: ProgrammeRef | None = None
    next_fire_epoch: int = 0
    created_at: int = 0
    last_fired_at: int = 0
    last_status: str = ""
    streaming_uri: str = ""
    streaming_title: str = ""
    streaming_provider: str = ""

    @property
    def display_label(self) -> str:
        return self.label or (self.programme.title if self.programme else "")

    def stop_at(self) -> int:
        """Planned stop instant of the current occurrence (0 = keep playing)."""
        if self.duration_min > 0 and self.next_fire_epoch > 0:
            return self.next_fire_epoch + self.duration_min * 60
        return 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "enabled": bool(self.enabled),
            "source": self.source,
            "station": self.station.to_dict(),
            "label": self.label,
            "schedule": self.recurrence.to_dict(),
            "duration_min": int(self.duration_min),
            "programme": self.programme.to_dict() if self.programme else None,
            "next_fire_epoch": int(self.next_fire_epoch),
            "created_at": int(self.created_at),
            "last_fired_at": int(self.last_fired_at),
            "last_status": self.last_status,
        }
        if self.streaming_uri:
            out["streaming_uri"] = self.streaming_uri
            out["streaming_title"] = self.streaming_title
            out["streaming_provider"] = self.streaming_provider
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> ScheduleEntry | None:
        if not isinstance(raw, dict):
            return None
        entry_id = raw.get("id")
        if not isinstance(entry_id, str) or not _ID_RE.match(entry_id):
            return None
        station = station_from_snapshot(raw.get("station"))
        rec = Recurrence.from_dict(raw.get("schedule"))
        if station is None or rec is None:
            return None
        source = raw.get("source") if raw.get("source") in SOURCES else "manual"
        status = raw.get("last_status") if raw.get("last_status") in STATUSES else ""
        dur_raw = raw.get("duration_min")
        duration = dur_raw if isinstance(dur_raw, int) and not isinstance(dur_raw, bool) else 0
        programme = ProgrammeRef.from_dict(raw.get("programme")) if raw.get("programme") is not None else None
        s_uri_raw = sanitize_text(raw.get("streaming_uri"), 1024)
        s_uri = s_uri_raw if (s_uri_raw.startswith("https://") or re.match(r"^spotify:[a-z]+:[A-Za-z0-9]+$", s_uri_raw)) else ""
        s_title = sanitize_text(raw.get("streaming_title"), 200)
        s_prov_raw = str(raw.get("streaming_provider") or "").strip().lower()
        s_prov = s_prov_raw if s_prov_raw in ("spotify", "apple_music", "amazon_music", "mpris") else ""
        return cls(
            id=entry_id,
            station=station,
            recurrence=rec,
            enabled=raw.get("enabled") is True,
            source=source,
            label=sanitize_text(raw.get("label"), MAX_LABEL),
            duration_min=max(0, min(MAX_DURATION_MIN, duration)),
            programme=programme,
            next_fire_epoch=clamp_epoch(raw.get("next_fire_epoch")),
            created_at=clamp_epoch(raw.get("created_at")),
            last_fired_at=clamp_epoch(raw.get("last_fired_at")),
            last_status=status,
            streaming_uri=s_uri,
            streaming_title=s_title,
            streaming_provider=s_prov,
        )


@dataclass
class ScheduleDoc:
    paused: bool = False
    entries: list[ScheduleEntry] = field(default_factory=list)
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "paused": bool(self.paused),
            "updated_at": int(self.updated_at),
            "entries": [e.to_dict() for e in self.entries[:MAX_ENTRIES]],
        }


@dataclass(frozen=True)
class UndoToken:
    entry: ScheduleEntry
    index: int


def same_start(current: ScheduleEntry | None, shown: ScheduleEntry) -> bool:
    """``current`` is still the start ``shown`` (station, time, days, stop time, on/off, label, programme)."""
    return current is not None and (
        current.station.uuid, current.station.stream_url, current.recurrence, current.duration_min,
        current.enabled, current.label, current.programme,
        current.streaming_uri, current.streaming_title, current.streaming_provider,
    ) == (shown.station.uuid, shown.station.stream_url, shown.recurrence, shown.duration_min, shown.enabled,
          shown.label, shown.programme,
          shown.streaming_uri, shown.streaming_title, shown.streaming_provider)


@dataclass
class DispatchResult:
    fire: ScheduleEntry | None = None
    stop_at: int = 0
    missed: list[ScheduleEntry] = field(default_factory=list)
    skipped: list[ScheduleEntry] = field(default_factory=list)
    changed: bool = False   # the document was modified (also when only a stale entry moved on)
    due_at: dict[str, int] = field(default_factory=dict)   # entry id -> the start it was due for

    @property
    def nothing(self) -> bool:
        return self.fire is None and not self.missed and not self.skipped


def parse_doc(raw: Any) -> ScheduleDoc:
    if not isinstance(raw, dict) or raw.get("version") != SCHEMA_VERSION:
        return ScheduleDoc()
    entries: list[ScheduleEntry] = []
    seen: set[str] = set()
    raw_entries = raw.get("entries")
    if isinstance(raw_entries, list):
        for item in raw_entries[: MAX_ENTRIES * 2]:
            entry = ScheduleEntry.from_dict(item)
            if entry is None or entry.id in seen:
                continue
            seen.add(entry.id)
            entries.append(entry)
            if len(entries) >= MAX_ENTRIES:
                break
    return ScheduleDoc(paused=raw.get("paused") is True, entries=entries, updated_at=clamp_epoch(raw.get("updated_at")))


# --------------------------------------------------------------------------- dispatcher rules


def advance(entry: ScheduleEntry, now: int, tz: _dt.tzinfo | None = None) -> None:
    """After a fire / miss / skip: one-shots switch off, repeats move to their next occurrence."""
    if not entry.recurrence.is_repeating:
        entry.enabled = False
        entry.next_fire_epoch = 0
        return
    entry.next_fire_epoch = entry.recurrence.next_after(max(int(now), entry.next_fire_epoch), tz)


def should_fire(entry: ScheduleEntry, now: int) -> bool:
    """Grace rules: up to 10 min late, or while the programme / planned duration still has a minute left."""
    nf = entry.next_fire_epoch
    ok = now - nf <= GRACE_SEC
    if not ok and entry.programme is not None and now < entry.programme.end_at - END_MARGIN_SEC:
        ok = True
    if not ok and entry.duration_min > 0 and now < nf + entry.duration_min * 60 - END_MARGIN_SEC:
        ok = True
    # a planned stop less than a minute away: nothing left worth starting (half the length for 1-minute starts,
    # so a start that is a few seconds late still plays)
    margin = min(END_MARGIN_SEC, entry.duration_min * 30)
    if ok and entry.duration_min > 0 and nf + entry.duration_min * 60 - now < margin:
        ok = False
    return ok


def _programme_match(entries: list[ScheduleEntry], provider: str, programme_id: str, station_uuid: str | None,
                     enabled_only: bool) -> ScheduleEntry | None:
    found: ScheduleEntry | None = None
    for entry in entries:
        if not (entry.programme and entry.programme.provider == provider and entry.programme.id == programme_id):
            continue
        if station_uuid is not None and entry.station.uuid != station_uuid:
            continue
        if entry.enabled:
            return entry
        if not enabled_only:
            found = found or entry
    return found


def compute_next_fire(entry: ScheduleEntry, now: int, tz: _dt.tzinfo | None = None) -> int:
    if not entry.enabled:
        return 0
    if entry.recurrence.kind == "once":
        return entry.recurrence.start_at
    return entry.recurrence.next_after(now, tz)


def dispatch(doc: ScheduleDoc, now: int, *, lookahead: int = LOOKAHEAD_SEC,
             tz: _dt.tzinfo | None = None) -> DispatchResult:
    """Applies the shared ``--run-scheduled`` rules to ``doc`` in place and returns what to do."""
    result = DispatchResult()
    if doc.paused:
        return result
    due = [e for e in doc.entries if e.enabled and 0 < e.next_fire_epoch <= now + lookahead]
    fireable: list[ScheduleEntry] = []
    for entry in due:
        if entry.last_fired_at and 0 <= now - entry.last_fired_at < REFIRE_GUARD_SEC:
            advance(entry, now, tz)          # this occurrence already fired (another path got there first)
            result.changed = True
            continue
        result.due_at[entry.id] = entry.next_fire_epoch
        if should_fire(entry, now):
            fireable.append(entry)
        else:
            entry.last_status = "missed"
            result.missed.append(entry)
    if fireable:
        # the most recent start wins; within one minute the earliest created entry wins
        winner = max(fireable, key=lambda e: (e.next_fire_epoch // 60, -e.created_at, e.id))
        result.fire = winner
        result.stop_at = winner.stop_at()
        winner.last_fired_at = now
        winner.last_status = "played"
        for entry in fireable:
            if entry is not winner:
                entry.last_status = "skipped"
                result.skipped.append(entry)
    for entry in [*result.missed, *result.skipped, *([result.fire] if result.fire else [])]:
        advance(entry, now, tz)
        result.changed = True
    return result


def earliest_fire(doc: ScheduleDoc) -> int:
    if doc.paused:
        return 0
    epochs = [e.next_fire_epoch for e in doc.entries if e.enabled and e.next_fire_epoch > 0]
    return min(epochs) if epochs else 0


def pending_entries(doc: ScheduleDoc, now: int) -> list[ScheduleEntry]:
    """Enabled entries still to come (what the bar icon shows), earliest first."""
    if doc.paused:
        return []
    items = [e for e in doc.entries if e.enabled and e.next_fire_epoch > now]
    return sorted(items, key=lambda e: (e.next_fire_epoch, e.created_at))


# --------------------------------------------------------------------------- store


def schedules_path() -> Path:
    return config_dir() / "schedules.json"


@contextmanager
def file_lock(path: Path, timeout: float = LOCK_TIMEOUT_SEC) -> Iterator[None]:
    """Exclusive ``flock`` on ``<path>.lock`` (0600, never a link). Raises TimeoutError after ``timeout``."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError(f"refusing lock file {lock_path}")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("schedules.json is locked") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class ScheduleStore:
    """schedules.json with a file lock around every read-modify-write."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
        zone: Callable[[], _dt.tzinfo] = local_zone,
        on_saved: Callable[[ScheduleDoc], None] | None = None,
    ) -> None:
        self._path = path or schedules_path()
        self._clock = clock
        self._zone = zone
        self.on_saved = on_saved

    @property
    def path(self) -> Path:
        return self._path

    def now(self) -> int:
        return int(self._clock())

    # -- reading (no lock: writes are atomic renames)

    def load(self) -> ScheduleDoc:
        return parse_doc(read_json_file(self._path, max_bytes=MAX_FILE_BYTES))

    def entries(self) -> list[ScheduleEntry]:
        return self.load().entries

    def get(self, entry_id: str) -> ScheduleEntry | None:
        return next((e for e in self.entries() if e.id == entry_id), None)

    def is_paused(self) -> bool:
        return self.load().paused

    def pending(self, now: int | None = None) -> list[ScheduleEntry]:
        return pending_entries(self.load(), self.now() if now is None else now)

    def next_pending(self, now: int | None = None) -> ScheduleEntry | None:
        items = self.pending(now)
        return items[0] if items else None

    def earliest_fire(self) -> int:
        return earliest_fire(self.load())

    def find_programme_entry(self, provider: str, programme_id: str, *, station_uuid: str | None = None,
                             enabled_only: bool = False) -> ScheduleEntry | None:
        """The start made for this programme (on ``station_uuid`` when given); an enabled one first.
        Simulcast items can share (provider, id) across stations, so callers pass the station."""
        return _programme_match(self.entries(), provider, programme_id, station_uuid, enabled_only)

    def conflicts(self, fire_epoch: int, *, exclude_id: str = "") -> list[ScheduleEntry]:
        """Enabled entries whose next start falls into the same minute (a warning, never a block)."""
        if fire_epoch <= 0:
            return []
        minute = fire_epoch // 60
        return [
            e for e in self.entries()
            if e.id != exclude_id and e.enabled and e.next_fire_epoch > 0 and e.next_fire_epoch // 60 == minute
        ]

    def preview_fire(self, recurrence: Recurrence, now: int | None = None) -> int:
        now = self.now() if now is None else now
        if recurrence.kind == "once":
            return recurrence.start_at
        return recurrence.next_after(now, self._zone())

    # -- writing

    @contextmanager
    def _transaction(self) -> Iterator[ScheduleDoc]:
        with file_lock(self._path):
            doc = self.load()
            yield doc
            doc.updated_at = self.now()
            encoded = _encode(doc)
            atomic_write_bytes(self._path, encoded, mode=0o600)
        if self.on_saved is not None:
            try:
                self.on_saved(doc)
            except Exception:
                pass

    def _validate_new(self, station: RadioStation | None, recurrence: Recurrence, now: int) -> None:
        if station is None or station.is_on_demand or not is_safe_stream_url(station.stream_url) or not station.uuid:
            raise ScheduleError("station", "no station")
        recurrence.validate()
        if recurrence.kind == "once" and recurrence.start_at <= now:
            raise ScheduleError("past", "start time is in the past")

    def check_new(self, station: RadioStation | None, recurrence: Recurrence, now: int | None = None) -> None:
        """Raises ScheduleError when this start could not be saved now (writes nothing)."""
        self._validate_new(station, recurrence, self.now() if now is None else now)

    def create_entry(
        self,
        *,
        station: RadioStation,
        recurrence: Recurrence,
        label: str = "",
        duration_min: int = 0,
        source: str = "manual",
        programme: ProgrammeRef | None = None,
        enabled: bool = True,
        streaming_uri: str = "",
        streaming_title: str = "",
        streaming_provider: str = "",
    ) -> ScheduleEntry:
        now = self.now()
        self._validate_new(station, recurrence, now)
        s_prov = streaming_provider.strip().lower()
        if s_prov not in ("spotify", "apple_music", "amazon_music", "mpris"):
            s_prov = ""
        clean_s_uri = sanitize_text(streaming_uri, 1024)
        if clean_s_uri and not (clean_s_uri.startswith("https://") or re.match(r"^spotify:[a-z]+:[A-Za-z0-9]+$", clean_s_uri)):
            raise ScheduleError("streaming", "invalid streaming URI")
        entry = ScheduleEntry(
            id=new_entry_id(),
            station=station,
            recurrence=recurrence,
            enabled=bool(enabled),
            source=source if source in SOURCES else "manual",
            label=sanitize_text(label, MAX_LABEL),
            duration_min=max(0, min(MAX_DURATION_MIN, int(duration_min or 0))),
            programme=programme,
            created_at=now,
            streaming_uri=clean_s_uri,
            streaming_title=sanitize_text(streaming_title, 200) if clean_s_uri else "",
            streaming_provider=s_prov if clean_s_uri else "",
        )
        with self._transaction() as doc:
            if len(doc.entries) >= MAX_ENTRIES:
                raise ScheduleError("full", "too many scheduled starts")
            existing = {e.id for e in doc.entries}
            while entry.id in existing:
                entry.id = new_entry_id()
            entry.next_fire_epoch = compute_next_fire(entry, now, self._zone())
            doc.entries.append(entry)
        return entry

    def update_entry(
        self,
        entry_id: str,
        *,
        station: RadioStation | None = None,
        recurrence: Recurrence | None = None,
        label: str | None = None,
        duration_min: int | None = None,
        enabled: bool | None = None,
        programme: ProgrammeRef | None | bool = True,
        streaming_uri: str | None = None,
        streaming_title: str | None = None,
        streaming_provider: str | None = None,
    ) -> ScheduleEntry:
        """Edits an entry; ``programme=True`` keeps the stored one, None removes it. A changed time starts
        the entry afresh (status cleared)."""
        now = self.now()
        with self._transaction() as doc:
            return self._apply_update(doc, entry_id, now, station=station, recurrence=recurrence, label=label,
                                      duration_min=duration_min, enabled=enabled, programme=programme,
                                      streaming_uri=streaming_uri, streaming_title=streaming_title,
                                      streaming_provider=streaming_provider)

    def update_if_unchanged(
        self,
        shown: ScheduleEntry,
        *,
        recurrence: Recurrence | None = None,
        duration_min: int | None = None,
        programme: ProgrammeRef | None | bool = True,
    ) -> ScheduleEntry | None:
        """Compare-and-update for a confirmed proposal: in ONE locked transaction, re-read the file, apply
        the change only while the stored start is still ``shown`` (``same_start``) and write once.

        Returns the updated copy, or None when the start changed or went away since it was shown (stale:
        nothing written). A ScheduleError or any other failure also leaves the file untouched."""
        now = self.now()
        with file_lock(self._path):
            doc = self.load()
            if not same_start(next((e for e in doc.entries if e.id == shown.id), None), shown):
                return None
            result = self._apply_update(doc, shown.id, now, recurrence=recurrence, duration_min=duration_min,
                                        programme=programme)
            self._write_locked(doc, now)
        self._notify(doc)
        return result

    def _apply_update(
        self,
        doc: ScheduleDoc,
        entry_id: str,
        now: int,
        *,
        station: RadioStation | None = None,
        recurrence: Recurrence | None = None,
        label: str | None = None,
        duration_min: int | None = None,
        enabled: bool | None = None,
        programme: ProgrammeRef | None | bool = True,
        streaming_uri: str | None = None,
        streaming_title: str | None = None,
        streaming_provider: str | None = None,
    ) -> ScheduleEntry:
        """update_entry's change on a loaded document (the caller holds the lock and writes)."""
        entry = next((e for e in doc.entries if e.id == entry_id), None)
        if entry is None:
            raise ScheduleError("missing", "entry not found")
        new_station = station or entry.station
        new_rec = recurrence or entry.recurrence
        if recurrence is not None:
            self._validate_new(new_station, new_rec, now)
        elif station is not None and not is_safe_stream_url(station.stream_url):
            raise ScheduleError("station", "no station")
        if recurrence is not None and recurrence != entry.recurrence:
            entry.last_status = ""
            entry.last_fired_at = 0
            if enabled is None:
                entry.enabled = True
        entry.station = new_station
        entry.recurrence = new_rec
        if streaming_uri is not None:
            clean_s_uri = sanitize_text(streaming_uri, 1024)
            if clean_s_uri and not (clean_s_uri.startswith("https://") or re.match(r"^spotify:[a-z]+:[A-Za-z0-9]+$", clean_s_uri)):
                raise ScheduleError("streaming", "invalid streaming URI")
            entry.streaming_uri = clean_s_uri
            entry.streaming_title = sanitize_text(streaming_title, 200) if (clean_s_uri and streaming_title is not None) else ("" if not clean_s_uri else entry.streaming_title)
            s_prov_raw = str(streaming_provider or "").strip().lower()
            entry.streaming_provider = s_prov_raw if (clean_s_uri and s_prov_raw in ("spotify", "apple_music", "amazon_music", "mpris")) else ("" if not clean_s_uri else entry.streaming_provider)
        if label is not None:
            entry.label = sanitize_text(label, MAX_LABEL)
        if duration_min is not None:
            entry.duration_min = max(0, min(MAX_DURATION_MIN, int(duration_min)))
        if programme is not True:
            entry.programme = programme if isinstance(programme, ProgrammeRef) else None
        if enabled is not None:
            if enabled and entry.recurrence.kind == "once" and entry.recurrence.start_at <= now:
                raise ScheduleError("past", "start time is in the past")
            entry.enabled = bool(enabled)
        entry.next_fire_epoch = compute_next_fire(entry, now, self._zone())
        return replace(entry)

    def set_enabled(self, entry_id: str, enabled: bool) -> ScheduleEntry:
        return self.update_entry(entry_id, enabled=enabled)

    def schedule_programme(
        self,
        *,
        station: RadioStation,
        programme: ProgrammeRef,
        recurrence: Recurrence,
        label: str = "",
        duration_min: int = 0,
        source: str = "programme",
    ) -> tuple[ScheduleEntry, str]:
        """Find, switch on or create the start for ``programme`` on ``station`` in one locked step.

        Returns (entry copy, mode): ``existing`` when an enabled start is already there (the file is not
        rewritten), ``enabled`` when a switched-off one was switched on, ``created`` for a new start."""
        now = self.now()
        self._validate_new(station, recurrence, now)
        with file_lock(self._path):
            doc = self.load()
            found = _programme_match(doc.entries, programme.provider, programme.id, station.uuid, False)
            if found is not None and found.enabled:
                return replace(found), "existing"
            if found is not None:
                if found.recurrence.kind == "once" and found.recurrence.start_at <= now:
                    raise ScheduleError("past", "start time is in the past")
                found.enabled = True
                found.next_fire_epoch = compute_next_fire(found, now, self._zone())
                entry, mode = found, "enabled"
            else:
                if len(doc.entries) >= MAX_ENTRIES:
                    raise ScheduleError("full", "too many scheduled starts")
                entry = ScheduleEntry(
                    id=new_entry_id(),
                    station=station,
                    recurrence=recurrence,
                    enabled=True,
                    source=source if source in SOURCES else "manual",
                    label=sanitize_text(label, MAX_LABEL),
                    duration_min=max(0, min(MAX_DURATION_MIN, int(duration_min or 0))),
                    programme=programme,
                    created_at=now,
                )
                ids = {e.id for e in doc.entries}
                while entry.id in ids:
                    entry.id = new_entry_id()
                entry.next_fire_epoch = compute_next_fire(entry, now, self._zone())
                doc.entries.append(entry)
                mode = "created"
            doc.updated_at = now
            atomic_write_bytes(self._path, _encode(doc), mode=0o600)
            result = replace(entry)
        if self.on_saved is not None:
            try:
                self.on_saved(doc)
            except Exception:
                pass
        return result, mode

    def undo_programme_schedule(
        self,
        entry_id: str,
        mode: str,
        programme: ProgrammeRef | None,
        *,
        expected: ScheduleEntry | None = None,
    ) -> bool:
        """Undo of ``schedule_programme``, in one locked step and only while the start is still what that
        call left: a ``created`` start is deleted, an ``enabled`` one switched off again. A start that was
        deleted, switched off, edited or given another programme since is left alone (False)."""
        if mode not in ("created", "enabled") or programme is None:
            return False
        with file_lock(self._path):
            doc = self.load()
            idx = next((i for i, e in enumerate(doc.entries) if e.id == entry_id), -1)
            if idx < 0:
                return False
            entry = doc.entries[idx]
            if not entry.enabled or entry.programme is None or (entry.programme.provider, entry.programme.id) != (
                    programme.provider, programme.id):
                return False
            if expected is not None and not same_start(entry, expected):
                return False
            if mode == "created":
                del doc.entries[idx]
            else:
                entry.enabled = False
                entry.next_fire_epoch = 0
            self._write_locked(doc, self.now())
        self._notify(doc)
        return True

    def delete_entry(self, entry_id: str) -> UndoToken | None:
        token: UndoToken | None = None
        with self._transaction() as doc:
            for idx, entry in enumerate(doc.entries):
                if entry.id == entry_id:
                    token = UndoToken(replace(entry), idx)
                    del doc.entries[idx]
                    break
        return token

    def delete_if_unchanged(self, shown: list[ScheduleEntry]) -> list[UndoToken] | None:
        """Compare-and-delete for a confirmed batch, all or nothing: in ONE locked transaction, re-read the
        file, check that EVERY start in ``shown`` is still stored as shown (``same_start``), delete them all
        in memory and write once.

        Returns the undo tokens (in deletion order), or None when the batch is empty or any start changed or
        went away since it was shown (stale: nothing written). Any failure before or during the single
        write (lock timeout, I/O error) leaves the file byte-identical: no batch is ever half-applied."""
        with file_lock(self._path):
            doc = self.load()
            current = {e.id: e for e in doc.entries}
            if not shown or any(not same_start(current.get(e.id), e) for e in shown):
                return None
            tokens: list[UndoToken] = []
            for wanted in shown:
                idx = next((i for i, e in enumerate(doc.entries) if e.id == wanted.id), -1)
                if idx >= 0:
                    tokens.append(UndoToken(replace(doc.entries[idx]), idx))
                    del doc.entries[idx]
            self._write_locked(doc, self.now())
        self._notify(doc)
        return tokens

    def restore(self, token: UndoToken | None) -> bool:
        return self.restore_many_if_absent([token] if token is not None else [])

    def restore_many_if_absent(self, tokens: list[UndoToken]) -> bool:
        """All-or-nothing compare-and-restore for Undo of a deletion (or batch deletion): in ONE locked
        transaction, re-read the file and put EVERY token back ONLY while NONE of their IDs currently
        exists in the store (and all fit within ``MAX_ENTRIES``). Returns False (nothing written) when
        ``tokens`` is empty, any ID is already present (re-created/edited/restored meanwhile), or the
        store has no room."""
        if not tokens:
            return False
        wanted_ids = [t.entry.id for t in tokens]
        if len(set(wanted_ids)) != len(wanted_ids):
            return False
        now = self.now()
        with file_lock(self._path):
            doc = self.load()
            existing = {e.id for e in doc.entries}
            if any(eid in existing for eid in wanted_ids) or len(doc.entries) + len(tokens) > MAX_ENTRIES:
                return False
            for t in tokens:
                self._restore_into(doc, t, now)
            self._write_locked(doc, now)
        self._notify(doc)
        return True

    def restore_many(self, tokens: list[UndoToken]) -> bool:
        """Puts deleted starts back (in the given order) in one locked all-or-nothing write; delegates to
        ``restore_many_if_absent`` so an existing ID is never overwritten and a batch is never half-restored."""
        return self.restore_many_if_absent(tokens)

    def revert_if_unchanged(self, before: ScheduleEntry, committed: ScheduleEntry) -> bool:
        """Compare-and-revert for Undo of a change: in ONE locked transaction, put ``before`` back at its
        place ONLY while the stored start with ``before.id`` still matches ``committed`` (``same_start``).
        Returns False (nothing written) when the start was edited or deleted since it was committed."""
        if before.id != committed.id:
            return False
        now = self.now()
        with file_lock(self._path):
            doc = self.load()
            idx = next((i for i, e in enumerate(doc.entries) if e.id == before.id), -1)
            if idx < 0 or not same_start(doc.entries[idx], committed):
                return False
            del doc.entries[idx]
            self._restore_into(doc, UndoToken(replace(before), idx), now)
            self._write_locked(doc, now)
        self._notify(doc)
        return True

    def _restore_into(self, doc: ScheduleDoc, token: UndoToken, now: int) -> bool:
        if any(e.id == token.entry.id for e in doc.entries) or len(doc.entries) >= MAX_ENTRIES:
            return False
        entry = replace(token.entry)
        if entry.recurrence.kind == "once" and entry.recurrence.start_at <= now and entry.enabled:
            entry.enabled = False   # its time went by while it was deleted: keep it, switched off
        entry.next_fire_epoch = compute_next_fire(entry, now, self._zone())
        doc.entries.insert(max(0, min(token.index, len(doc.entries))), entry)
        return True

    def _write_locked(self, doc: ScheduleDoc, now: int) -> None:
        """The one atomic write of a transaction (caller holds file_lock). Encodes first, so an oversized
        document raises before anything is written."""
        doc.updated_at = now
        atomic_write_bytes(self._path, _encode(doc), mode=0o600)

    def _notify(self, doc: ScheduleDoc) -> None:
        if self.on_saved is not None:
            try:
                self.on_saved(doc)
            except Exception:
                pass

    def set_paused(self, paused: bool) -> None:
        """Pause all / resume. On resume, starts that fell into the pause do not fire late: repeats move to
        their next occurrence, one-shots are switched off as missed (no notification)."""
        now = self.now()
        tz = self._zone()
        with self._transaction() as doc:
            if doc.paused and not paused:
                for e in doc.entries:
                    if not e.enabled or not (0 < e.next_fire_epoch <= now):
                        continue
                    if e.recurrence.is_repeating:
                        e.next_fire_epoch = e.recurrence.next_after(now, tz)
                    else:
                        e.enabled = False
                        e.next_fire_epoch = 0
                        e.last_status = "missed"
            doc.paused = bool(paused)

    def mark_status(self, entry_id: str, status: str) -> None:
        if status not in STATUSES:
            return
        with self._transaction() as doc:
            for entry in doc.entries:
                if entry.id == entry_id:
                    entry.last_status = status

    def claim_due(self, now: int | None = None, *, lookahead: int = LOOKAHEAD_SEC) -> DispatchResult:
        """Locks, applies the dispatcher rules and saves. Saves nothing when nothing was due."""
        now = self.now() if now is None else int(now)
        with file_lock(self._path):
            doc = self.load()
            result = dispatch(doc, now, lookahead=lookahead, tz=self._zone())
            if not result.changed:
                return result
            doc.updated_at = now
            atomic_write_bytes(self._path, _encode(doc), mode=0o600)
        if self.on_saved is not None:
            try:
                self.on_saved(doc)
            except Exception:
                pass
        return result

    def refresh_repeats(self, now: int | None = None) -> bool:
        """Recomputes future repeat starts in the CURRENT zone (the time zone changed). Entries already
        due are left for the dispatcher. Saves (and returns True) only when something moved."""
        now = self.now() if now is None else int(now)
        tz = self._zone()

        def moved(doc: ScheduleDoc) -> dict[str, int]:
            out: dict[str, int] = {}
            for e in doc.entries:
                if e.enabled and e.recurrence.is_repeating and (e.next_fire_epoch > now or e.next_fire_epoch == 0):
                    if e.next_fire_epoch and e.recurrence.next_after(e.next_fire_epoch - 1, tz) == e.next_fire_epoch:
                        # still an occurrence in this zone: keep it (the dispatcher may have advanced it past
                        # a start it skipped or played a few seconds early; pulling it back would fire again)
                        continue
                    nxt = e.recurrence.next_after(now, tz)
                    if nxt != e.next_fire_epoch:
                        out[e.id] = nxt
            return out

        if not moved(self.load()):
            return False
        with self._transaction() as doc:
            targets = moved(doc)
            for e in doc.entries:
                if e.id in targets:
                    e.next_fire_epoch = targets[e.id]
        return True


def _encode(doc: ScheduleDoc) -> bytes:
    data = json.dumps(doc.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise ScheduleError("full", "schedules.json would exceed its size cap")
    return data


# --------------------------------------------------------------------------- systemd user timer


def systemd_user_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "systemd" / "user"


def is_safe_exec_path(path: str) -> bool:
    return bool(path) and len(path) <= 512 and bool(_SAFE_EXEC_RE.match(path)) and "/../" not in path \
        and not path.endswith("/..") and "/./" not in path


def installed_exec_path() -> str | None:
    """The installed plugin's toggle script (canonical), or None when this copy is not an installed
    plugin under ``$XDG_CONFIG_HOME/omarchy/plugins/`` (a dev checkout never gets units)."""
    base = os.environ.get("XDG_CONFIG_HOME")
    cfg = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    try:
        plugins = (cfg / "omarchy" / "plugins").resolve(strict=True)
        toggle = (plugin_root() / TOGGLE_NAME).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if toggle.parent.parent != plugins or not os.access(toggle, os.X_OK):
        return None
    text = str(toggle)
    return text if is_safe_exec_path(text) else None


SERVICE_UNIT_MARKER = "# Written by Earth Radio Map (ubruckhaus.earth-radio-map): starts scheduled radio starts.\n"
TIMER_UNIT_MARKER = (
    "# Written by Earth Radio Map (ubruckhaus.earth-radio-map): "
    "the earliest scheduled start (rewritten after every change).\n"
)
_LEGACY_TIMER_MARKER = (
    "# Written by Earth Radio Map: the earliest scheduled start (rewritten after every change).\n"
)
_SERVICE_MARKERS = (SERVICE_UNIT_MARKER,)
_TIMER_MARKERS = (TIMER_UNIT_MARKER, _LEGACY_TIMER_MARKER)


def service_unit_text(exec_path: str) -> str:
    if not is_safe_exec_path(exec_path):
        raise ValueError("unsafe ExecStart path")
    return (
        SERVICE_UNIT_MARKER
        + "# Holds no user data; the schedule itself is ~/.config/omarchy/earth-radio-map/schedules.json.\n"
        "[Unit]\n"
        "Description=Earth Radio Map scheduled start\n"
        "Requisite=graphical-session.target\n"
        "After=graphical-session.target\n"
        f"ConditionPathExists={exec_path}\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_path} --run-scheduled\n"
    )


def on_calendar(epoch: int) -> str:
    return _dt.datetime.fromtimestamp(int(epoch), _UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def timer_unit_text(epoch: int) -> str:
    return (
        TIMER_UNIT_MARKER
        + "[Unit]\n"
        "Description=Earth Radio Map next scheduled start\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar(epoch)}\n"
        "AccuracySec=1s\n"
        "Persistent=true\n"
        f"Unit={SERVICE_UNIT}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def default_systemctl_runner(args: list[str]) -> int:
    """``systemctl --user <args>`` as an argv list (no shell), 15 s at most, output discarded."""
    exe = shutil.which("systemctl")
    if not exe:
        return 127
    try:
        return subprocess.run(
            [exe, "--user", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def _read_small_text(path: Path) -> str | None:
    raw = read_regular_nofollow(path, max_bytes=16384)
    return raw.decode("utf-8", "replace") if raw is not None else None


def _unit_state(path: Path, markers: tuple[str, ...], required_line: str) -> tuple[str, str | None]:
    """Classify a systemd unit path as ``("absent", None)``, ``("owned", text)`` or ``("foreign", None)``.

    Only a regular file (never a symlink, directory or FIFO) owned by the current user whose content
    carries Earth Radio Map's own header marker and expected unit signature is confirmed as owned.
    """
    try:
        linfo = os.lstat(path)
    except FileNotFoundError:
        return ("absent", None)
    except OSError:
        return ("foreign", None)
    if not stat.S_ISREG(linfo.st_mode) or linfo.st_uid != os.getuid() or linfo.st_size > 16384:
        return ("foreign", None)
    text = _read_small_text(path)
    if text is None:
        return ("foreign", None)
    if text.startswith(markers) and required_line in text.splitlines():
        return ("owned", text)
    return ("foreign", None)


def _write_new_unit_exclusively(path: Path, data: bytes, mode: int = 0o644) -> bool:
    """Create ``path`` only if it still does not exist (atomic temp + hardlink, or O_EXCL fallback).

    Returns True if created, False if ``path`` already exists (e.g. a concurrent user unit).
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    for _ in range(12):
        tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}"
        try:
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
            )
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp, path)
                return True
            except FileExistsError:
                return False
            except OSError:
                try:
                    dfd = os.open(
                        path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        mode,
                    )
                except FileExistsError:
                    return False
                with os.fdopen(dfd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                return True
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    raise FileExistsError(f"Could not allocate temp file for {path}")


class TimerSync:
    """Keeps ``omarchy-earth-radio-map-schedule.{service,timer}`` in step with the earliest start.

    ``runner`` takes the argument list after ``systemctl --user`` and returns the exit code; tests inject a
    fake (the real ``systemctl`` is never needed to test this). ``exec_path`` None disables the timer.
    Ownership of both unit paths is verified before writing, replacing, disabling or removing either file."""

    def __init__(
        self,
        *,
        exec_path: str | None,
        runner: Callable[[list[str]], int] | None = None,
        unit_dir: Path | None = None,
    ) -> None:
        self._exec = exec_path if exec_path and is_safe_exec_path(exec_path) else None
        self._runner = runner or default_systemctl_runner
        self._unit_dir = unit_dir
        self._lock = threading.Lock()
        # the (service, timer) texts this object loaded and started with every step exiting 0; None
        # until then, after any failure and after a removal. Unit files on disk alone never prove that
        # systemd loaded them (a failed daemon-reload leaves the old timer enabled and active).
        self._armed: tuple[str, str] | None = None

    @property
    def enabled(self) -> bool:
        return self._exec is not None

    def unit_dir(self) -> Path:
        return self._unit_dir or systemd_user_dir()

    def sync(self, earliest_epoch: int) -> str:
        """Returns "armed", "unchanged", "removed", "absent", "conflict", "failed" or "disabled".

        "armed" only when ``daemon-reload``, ``enable`` and ``restart`` of the timer all succeeded;
        any failing step is "failed" (the UI says so, ``timer_not_armed``). "unchanged" only when this
        object itself armed exactly these unit texts (every step exited 0) AND the timer is still
        enabled and active (systemctl ``is-enabled`` / ``is-active``). Matching files alone never count:
        after a failed activation (an old timer may still be active on its old time) and in a new process
        the units are loaded and the timer restarted again, so a retry always re-activates."""
        if self._exec is None:
            return "disabled"
        with self._lock:
            udir = self.unit_dir()
            svc, tmr = udir / SERVICE_UNIT, udir / TIMER_UNIT
            svc_state, svc_cur = _unit_state(svc, _SERVICE_MARKERS, "Description=Earth Radio Map scheduled start")
            tmr_state, tmr_cur = _unit_state(tmr, _TIMER_MARKERS, f"Unit={SERVICE_UNIT}")
            if svc_state == "foreign" or tmr_state == "foreign":
                return "conflict"
            if earliest_epoch <= 0:
                self._armed = None
                if svc_state == "absent" and tmr_state == "absent":
                    return "absent"
                if tmr_state == "owned":
                    self._runner(["disable", "--now", TIMER_UNIT])
                for p, st in ((tmr, tmr_state), (svc, svc_state)):
                    if st == "owned":
                        try:
                            p.unlink()
                        except OSError:
                            pass
                self._runner(["daemon-reload"])
                return "removed"
            svc_text = service_unit_text(self._exec)
            tmr_text = timer_unit_text(earliest_epoch)
            wanted = (svc_text, tmr_text)
            if svc_cur == svc_text and tmr_cur == tmr_text:
                if self._armed == wanted and self._timer_active():
                    return "unchanged"
                return self._activate(wanted)
            self._armed = None
            udir.mkdir(parents=True, exist_ok=True, mode=0o755)
            created_svc = False
            if svc_cur != svc_text:
                if svc_state == "absent":
                    if not _write_new_unit_exclusively(svc, svc_text.encode("utf-8"), mode=0o644):
                        return "conflict"
                    created_svc = True
                else:
                    atomic_write_bytes(svc, svc_text.encode("utf-8"), mode=0o644)
            if tmr_cur != tmr_text:
                if tmr_state == "absent":
                    if not _write_new_unit_exclusively(tmr, tmr_text.encode("utf-8"), mode=0o644):
                        if created_svc:
                            try:
                                svc.unlink()
                            except OSError:
                                pass
                        return "conflict"
                else:
                    atomic_write_bytes(tmr, tmr_text.encode("utf-8"), mode=0o644)
            return self._activate(wanted)

    def _timer_active(self) -> bool:
        """The timer is enabled and active (one whose start has passed stays "active (elapsed)")."""
        return (self._runner(["is-enabled", "--quiet", TIMER_UNIT]) == 0
                and self._runner(["is-active", "--quiet", TIMER_UNIT]) == 0)

    def _activate(self, wanted: tuple[str, str]) -> str:
        """daemon-reload, enable and restart the timer: "armed" only when every step exited 0; only
        then are these unit texts remembered as loaded (matching files on a later sync are trusted)."""
        self._armed = None
        for args in (["daemon-reload"], ["enable", TIMER_UNIT], ["restart", TIMER_UNIT]):
            if self._runner(args) != 0:
                return "failed"
        self._armed = wanted
        return "armed"


# sync() results after which no timer will start the app while it is closed: the UI says so
TIMER_NOT_ARMED = frozenset({"failed", "conflict"})
TIMER_RETRY_SEC = 60
TIMER_FAILED_TEXT = N_(
    "The system timer for scheduled starts could not be set up: starts happen only while Earth Radio Map "
    "is running. It is tried again every minute."
)
TIMER_FAILED_QUIT_TEXT = N_(
    "Scheduled starts will not happen while Earth Radio Map is closed: the system timer could not be set up."
)


def timer_not_armed(result: str | None) -> bool:
    """Whether a TimerSync.sync() result means scheduled starts depend on the app running."""
    return result in TIMER_NOT_ARMED
