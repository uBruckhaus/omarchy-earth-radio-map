"""Signed per-continent programme guide lists (SPEC §10): download, verify, install, merge.

Published next to the code on GitHub (``guides/`` on ``main``): ``index.json`` (signed with
``ssh-keygen -Y sign -n radio-guides`` → ``index.json.sig``) and one ``<continent>.json`` per continent,
covered by its sha256 in the index. Only ``raw.githubusercontent.com`` is contacted, only when the user
clicks Check / Update in Settings. The files hold data only (guide addresses of public stations in the
registry format), never code: each is validated as strictly as the bundled registry.

Storage: ``~/.config/omarchy/earth-radio-map/guides/`` (0700) with ``state.json`` and the verified
continent files (0600, atomic). Effective registry = the bundled ``programme_sources.json`` with every
INSTALLED continent replacing the bundled stations of that continent; a switched-off continent gives
no guides at all. A newer index is required for every install (rollback refused).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import net
from .continents import COUNTRY_TO_CONTINENT, VIEW_TABS
from .paths import atomic_write_bytes, atomic_write_json, config_dir, read_json_file, read_regular_nofollow

CONTINENTS: tuple[str, ...] = tuple(v.id for v in VIEW_TABS if v.id in
                                    ("europe", "north_america", "south_america", "asia", "africa", "oceania"))
BASE_URL = "https://raw.githubusercontent.com/uBruckhaus/omarchy-earth-radio-map/main/guides/"
GUIDE_HOST = "raw.githubusercontent.com"
USER_AGENT = "EarthRadioMap/0.7 (guide lists)"
MAX_INDEX_BYTES = 64 * 1024
MAX_SIG_BYTES = 4 * 1024
MAX_CONTINENT_BYTES = 1024 * 1024
MAX_STATIONS_PER_FILE = 2000
MAX_PROVIDERS_PER_FILE = 50
MAX_STRING = 1000
FETCH_TIMEOUT = 15.0
VERIFY_TIMEOUT = 10.0
SAFE_PATH = "/usr/bin:/bin"               # ssh-keygen is looked up only here, never on the inherited PATH

PRINCIPAL = "guides@radio"
NAMESPACE = "radio-guides"
# The developer's Ed25519 signing key (public half; SHA256:2r1zaEzpkQejNBRNSf4w5KL39N77YfaGpmzvGC1KiOo).
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILvN6j4u9Zt6KjftE5AdoX3KkEvfiaBFfXkkXiWD3Vb3"
ALLOWED_SIGNERS = f'{PRINCIPAL} namespaces="{NAMESPACE}" {PUBLIC_KEY}'

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_KEY_RE = re.compile(r"[a-z0-9_]{1,64}")
_PROVIDER_ID_RE = re.compile(r"[a-z0-9_]{1,40}")
STATION_FIELDS = frozenset({"key", "names", "country", "continent", "match", "provider", "params", "verified"})
PROVIDER_FIELDS = frozenset({"type", "label", "hosts", "url_template", "file_timezone", "days_ahead", "days_back",
                             "probe", "terms", "si_url", "host_from"})
PROVIDER_TYPES = frozenset({"spi", "bbc_rms", "orf_audioapi", "azuracast", "abc_au", "npr_composer"})
GENRE_MAPS = ("tva_content_cs", "orf_ressort", "label_keywords", "observed_labels")


class GuideError(Exception):
    """``code``: offline | http | signature | no_ssh_keygen | format | rollback | hash | invalid | missing |
    cancelled | storage."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- signature


def verify_signature(data: bytes, sig: bytes, *, allowed_signers: str = ALLOWED_SIGNERS,
                     ssh_keygen: str | None = None, run: Callable[..., Any] = subprocess.run) -> None:
    """``ssh-keygen -Y verify`` of ``data`` (stdin) against the embedded allowed signer; raises GuideError."""
    if not sig.startswith(b"-----BEGIN SSH SIGNATURE-----") or len(sig) > MAX_SIG_BYTES:
        raise GuideError("signature", "not an SSH signature")
    binary = ssh_keygen or shutil.which("ssh-keygen", path=SAFE_PATH)
    if not binary:
        raise GuideError("no_ssh_keygen", "ssh-keygen is not installed")
    with tempfile.TemporaryDirectory(prefix="erm-guides-") as tmp:
        os.chmod(tmp, 0o700)
        signers = Path(tmp) / "allowed_signers"
        sig_path = Path(tmp) / "index.json.sig"
        signers.write_text(allowed_signers + "\n", encoding="utf-8")
        sig_path.write_bytes(sig)
        argv = [binary, "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL, "-n", NAMESPACE, "-s", str(sig_path)]
        try:
            # no output is read (nothing unbounded): the exit code is the answer
            proc = run(argv, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=VERIFY_TIMEOUT, env={"PATH": SAFE_PATH, "LC_ALL": "C"}, check=False)
        except (OSError, subprocess.SubprocessError) as err:
            raise GuideError("signature", str(err)[:200]) from None
        if proc.returncode != 0:
            raise GuideError("signature", f"ssh-keygen refused the signature (exit {proc.returncode})")


# --------------------------------------------------------------------------- validation


@dataclass(frozen=True)
class IndexEntry:
    file: str
    sha256: str
    stations: int
    providers: int


@dataclass(frozen=True)
class GuideIndex:
    version: int
    generated: str
    continents: dict[str, IndexEntry]


def parse_index(raw_bytes: bytes) -> GuideIndex:
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise GuideError("format", "index is not JSON") from None
    if not isinstance(raw, dict) or raw.get("format") != 1:
        raise GuideError("format", "unknown index format")
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version < 2 ** 31:
        raise GuideError("format", "bad version")
    generated = raw.get("generated") if isinstance(raw.get("generated"), str) else ""
    conts = raw.get("continents")
    if not isinstance(conts, dict):
        raise GuideError("format", "no continents")
    out: dict[str, IndexEntry] = {}
    for cid, e in conts.items():
        if cid not in CONTINENTS or not isinstance(e, dict):
            continue                                  # an unknown continent id is ignored
        sha, n_st, n_pr = e.get("sha256"), e.get("stations"), e.get("providers")
        if e.get("file") != f"{cid}.json" or not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GuideError("format", f"bad entry for {cid}")
        ints = [v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100_000 else 0 for v in (n_st, n_pr)]
        out[cid] = IndexEntry(f"{cid}.json", sha, ints[0], ints[1])
    return GuideIndex(version, generated[:10] if _DATE_RE.fullmatch(generated[:10]) else "", out)


def _strings_ok(value: Any, depth: int = 0) -> bool:
    if depth > 8:
        return False
    if isinstance(value, str):
        return len(value) <= MAX_STRING
    if isinstance(value, dict):
        return len(value) <= 600 and all(isinstance(k, str) and len(k) <= 80 and _strings_ok(v, depth + 1)
                                         for k, v in value.items())
    if isinstance(value, list):
        return len(value) <= 600 and all(_strings_ok(v, depth + 1) for v in value)
    return value is None or isinstance(value, (bool, int, float))


def station_continent(station: dict[str, Any]) -> str:
    """A registry station's continent: its ``continent`` field, else from its country."""
    cid = station.get("continent")
    if isinstance(cid, str) and cid in CONTINENTS:
        return cid
    return COUNTRY_TO_CONTINENT.get(str(station.get("country") or "").upper(), "")


def validate_continent(raw: Any, continent: str) -> tuple[dict[str, Any], list[str]]:
    """The registry subset of one continent file: unknown providers/fields and stations of other
    continents are dropped (listed in the problems); a wrong shape raises GuideError("invalid")."""
    if not isinstance(raw, dict) or raw.get("continent") != continent:
        raise GuideError("invalid", "not this continent's file")
    providers = raw.get("providers")
    stations = raw.get("stations")
    if not isinstance(providers, dict) or not isinstance(stations, list):
        raise GuideError("invalid", "providers or stations missing")
    if len(providers) > MAX_PROVIDERS_PER_FILE or len(stations) > MAX_STATIONS_PER_FILE:
        raise GuideError("invalid", "too many entries")
    problems: list[str] = []
    clean_prov: dict[str, Any] = {}
    for pid, p in providers.items():
        if (not isinstance(pid, str) or not _PROVIDER_ID_RE.fullmatch(pid) or "__" in pid or not isinstance(p, dict)
                or p.get("type") not in PROVIDER_TYPES or set(p) - PROVIDER_FIELDS or not _strings_ok(p)):
            problems.append(f"provider {str(pid)[:40]} dropped")
            continue
        # A downloaded list never switches the AzuraCast stream probe on (code constant + bundled only).
        clean_prov[pid] = {k: v for k, v in p.items() if k != "probe"}
    clean_st: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in stations:
        ok = (isinstance(s, dict) and not set(s) - STATION_FIELDS and _strings_ok(s)
              and isinstance(s.get("key"), str) and _KEY_RE.fullmatch(s["key"]) and s["key"] not in seen
              and s.get("provider") in clean_prov and station_continent(s) == continent)
        if not ok:
            problems.append(f"station {str(s.get('key') if isinstance(s, dict) else '?')[:40]} dropped")
            continue
        seen.add(s["key"])
        clean_st.append(s)
    used = {s["provider"] for s in clean_st}
    for pid in [p for p in clean_prov if p not in used]:
        problems.append(f"provider {pid} unused, dropped")
        del clean_prov[pid]
    gm_raw = raw.get("genre_map") if isinstance(raw.get("genre_map"), dict) else {}
    genre_map: dict[str, Any] = {}
    for name in GENRE_MAPS:
        sub = gm_raw.get(name)
        if isinstance(sub, dict) and _strings_ok(sub):
            genre_map[name] = sub
    return {"providers": clean_prov, "stations": clean_st, "genre_map": genre_map}, problems


# --------------------------------------------------------------------------- storage + merge


def guides_dir(create: bool = False) -> Path:
    path = config_dir() / "guides"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def _empty_state() -> dict[str, Any]:
    return {"format": 1, "index_version": 0, "continents": {}}


MAX_EPOCH = 32503680000                   # year 3000: beyond that a stored date is garbage


def _epoch(value: Any) -> int:
    """A stored timestamp, or 0 (bools, floats, negative or absurd values)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_EPOCH else 0


def load_state(folder: Path | None = None) -> dict[str, Any]:
    folder = folder or guides_dir()
    raw = read_json_file(folder / "state.json", max_bytes=MAX_INDEX_BYTES)
    state = _empty_state()
    if not isinstance(raw, dict):
        return state
    v = raw.get("index_version")
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2 ** 31:
        state["index_version"] = v
    conts = raw.get("continents") if isinstance(raw.get("continents"), dict) else {}
    for cid in CONTINENTS:
        e = conts.get(cid)
        if not isinstance(e, dict):
            continue
        sha = e.get("sha256") if isinstance(e.get("sha256"), str) and _SHA_RE.fullmatch(e["sha256"]) else ""
        state["continents"][cid] = {"sha256": sha, "updated_at": _epoch(e.get("updated_at")),
                                    "enabled": e.get("enabled") is not False,
                                    "stations_updated_at": _epoch(e.get("stations_updated_at"))}
    return state


def save_state(state: dict[str, Any], folder: Path | None = None) -> None:
    folder = folder or guides_dir(create=True)
    atomic_write_json(folder / "state.json", state, mode=0o600)


def state_stamp(folder: Path | None = None) -> tuple[str, int, int, int]:
    """Changes whenever state.json changes (cache key of the effective registry): every save is an
    atomic rename, so the inode changes even when mtime and size do not (coarse mtime ticks)."""
    folder = folder or guides_dir()
    try:
        st = os.lstat(folder / "state.json")
        return (str(folder), st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (str(folder), 0, 0, 0)


def installed_continent(cid: str, sha: str, folder: Path | None = None) -> dict[str, Any] | None:
    """The installed, still intact continent file (its bytes must still match the recorded sha256)."""
    folder = folder or guides_dir()
    if not sha:
        return None
    data = read_regular_nofollow(folder / f"{cid}.json", max_bytes=MAX_CONTINENT_BYTES)
    if data is None or hashlib.sha256(data).hexdigest() != sha:
        return None
    try:
        clean, _problems = validate_continent(json.loads(data.decode("utf-8")), cid)
    except (ValueError, UnicodeDecodeError, RecursionError, GuideError):
        return None
    return clean


def namespaced(cid: str, pid: str) -> str:
    """An installed continent's provider id ("europe__bbc_rms"): it can never replace a bundled
    provider or one of another continent (radio/programme.py keeps the part after "__" as base id)."""
    return f"{cid}__{pid}"


def effective_raw(bundled: Any, folder: Path | None = None) -> dict[str, Any]:
    """Bundled registry + installed continents (each replaces the bundled stations of its continent);
    switched-off continents contribute no stations. Installed providers are namespaced per continent
    and their genre maps only add entries, so one continent's list never changes what another (or the
    bundled registry) uses."""
    if not isinstance(bundled, dict):
        bundled = {}
    state = load_state(folder)
    providers = dict(bundled.get("providers") or {}) if isinstance(bundled.get("providers"), dict) else {}
    genre_map = {k: (dict(v) if isinstance(v, dict) else v)
                 for k, v in (bundled.get("genre_map") or {}).items()} if isinstance(bundled.get("genre_map"), dict) else {}
    bundled_st = [s for s in (bundled.get("stations") or []) if isinstance(s, dict)]
    replaced: set[str] = set()
    added: list[dict[str, Any]] = []
    for cid in CONTINENTS:
        entry = state["continents"].get(cid, {})
        if not entry.get("enabled", True):
            replaced.add(cid)
            continue
        inst = installed_continent(cid, entry.get("sha256", ""), folder)
        if inst is None:
            continue
        replaced.add(cid)
        for pid, prov in inst["providers"].items():
            providers[namespaced(cid, pid)] = prov
        for name, sub in inst["genre_map"].items():
            base = genre_map.get(name)
            genre_map[name] = {**sub, **base} if isinstance(base, dict) else dict(sub)
        added += [{**s, "provider": namespaced(cid, s["provider"])} for s in inst["stations"]]
    stations = [s for s in bundled_st if station_continent(s) not in replaced]
    keys = {s.get("key") for s in stations}
    for s in added:
        if s.get("key") not in keys:
            keys.add(s.get("key"))
            stations.append(s)
    return {**bundled, "providers": providers, "stations": stations, "genre_map": genre_map}


# --------------------------------------------------------------------------- updater


def _fetch_default(url: str, *, max_bytes: int) -> bytes:
    return net.fetch(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"},
                     max_bytes=max_bytes, timeout=FETCH_TIMEOUT, max_redirects=0,
                     allow_host=lambda h: h == GUIDE_HOST)


@dataclass
class UpdateResult:
    continent: str
    changed: bool
    stations: int
    problems: list[str] = field(default_factory=list)


class GuideUpdater:
    """Check / install signed guide lists. Network only through ``fetch`` (one host), on request."""

    def __init__(self, folder: Path | None = None, *, base_url: str = BASE_URL,
                 fetch: Callable[..., bytes] | None = None, verify: Callable[[bytes, bytes], None] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._folder = folder
        self.base_url = base_url
        self._fetch = fetch or _fetch_default
        self._verify = verify or verify_signature
        self._clock = clock
        self._lock = threading.RLock()        # every state.json read-modify-write (worker + GTK thread)
        self.last_index: GuideIndex | None = None

    @property
    def folder(self) -> Path:
        return self._folder or guides_dir()

    def _get(self, name: str, cap: int, cancel: threading.Event | None) -> bytes:
        if cancel is not None and cancel.is_set():
            raise GuideError("cancelled")
        try:
            return self._fetch(self.base_url + name, max_bytes=cap)
        except net.FetchError as err:
            if err.kind == "http_status":
                raise GuideError("http", f"HTTP {err.status}") from None
            raise GuideError("offline", err.kind) from None

    def fetch_index(self, cancel: threading.Event | None = None) -> GuideIndex:
        """index.json + its signature, verified; refused when older than what is installed."""
        data = self._get("index.json", MAX_INDEX_BYTES, cancel)
        sig = self._get("index.json.sig", MAX_SIG_BYTES, cancel)
        self._verify(data, sig)
        index = parse_index(data)
        if index.version < load_state(self._folder)["index_version"]:
            raise GuideError("rollback", f"index {index.version} is older than the installed one")
        self.last_index = index
        return index

    def status(self) -> dict[str, dict[str, Any]]:
        """Per continent: installed (bool), updated_at, enabled, update_available (None = not checked)."""
        state = load_state(self._folder)
        out = {}
        for cid in CONTINENTS:
            e = state["continents"].get(cid, {})
            available = None
            if self.last_index is not None:
                entry = self.last_index.continents.get(cid)
                available = entry is not None and entry.sha256 != e.get("sha256", "")
            out[cid] = {"installed": bool(e.get("sha256")), "updated_at": e.get("updated_at", 0),
                        "stations_updated_at": e.get("stations_updated_at", 0),
                        "enabled": e.get("enabled", True), "update_available": available}
        return out

    def update(self, continent: str, *, index: GuideIndex | None = None,
               cancel: threading.Event | None = None) -> UpdateResult:
        if continent not in CONTINENTS:
            raise GuideError("missing", continent)
        index = index or self.fetch_index(cancel)
        entry = index.continents.get(continent)
        if entry is None:
            raise GuideError("missing", f"{continent} is not in the list")
        state = load_state(self._folder)
        if index.version < state["index_version"]:
            raise GuideError("rollback", f"index {index.version} is older than the installed one")
        current = state["continents"].get(continent, {})
        if current.get("sha256") == entry.sha256 and installed_continent(continent, entry.sha256, self._folder):
            self._record(continent, entry.sha256, index.version)
            return UpdateResult(continent, False, entry.stations)
        data = self._get(entry.file, MAX_CONTINENT_BYTES, cancel)
        if hashlib.sha256(data).hexdigest() != entry.sha256:
            raise GuideError("hash", f"{entry.file} does not match the signed list")
        try:
            raw = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise GuideError("invalid", "not JSON") from None
        clean, problems = validate_continent(raw, continent)
        if cancel is not None and cancel.is_set():
            raise GuideError("cancelled")
        with self._lock:
            folder = self._folder or guides_dir(create=True)
            folder.mkdir(mode=0o700, exist_ok=True)
            try:
                atomic_write_bytes(folder / entry.file, data, mode=0o600)
            except OSError as err:
                raise GuideError("storage", str(err)[:200]) from None
            self._record(continent, entry.sha256, index.version)
        return UpdateResult(continent, True, len(clean["stations"]), problems)

    def _record(self, continent: str, sha: str, version: int) -> None:
        with self._lock:
            state = load_state(self._folder)
            e = state["continents"].setdefault(continent, {"enabled": True, "stations_updated_at": 0})
            e["sha256"] = sha
            e["updated_at"] = int(self._clock())
            state["index_version"] = max(state["index_version"], version)
            self._save(state)

    def mark_stations_updated(self, continent: str) -> None:
        with self._lock:
            state = load_state(self._folder)
            e = state["continents"].setdefault(continent, {"sha256": "", "updated_at": 0, "enabled": True})
            e["stations_updated_at"] = int(self._clock())
            self._save(state)

    def set_enabled(self, continent: str, enabled: bool) -> None:
        if continent not in CONTINENTS:
            return
        with self._lock:
            state = load_state(self._folder)
            e = state["continents"].setdefault(continent, {"sha256": "", "updated_at": 0, "stations_updated_at": 0})
            e["enabled"] = bool(enabled)
            self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        folder = self._folder or guides_dir(create=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        try:
            save_state(state, folder)
        except OSError as err:
            raise GuideError("storage", str(err)[:200]) from None
