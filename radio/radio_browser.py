"""Radio Browser API client with DNS mirror discovery, failover, and 24h disk cache."""

from __future__ import annotations

import json
import random
import socket
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Callable

from . import net
from .paths import MAX_JSON_BYTES, atomic_write_json, cache_dir, read_json_file
from .station import RadioStation, finite_float

USER_AGENT = net.USER_AGENT
FALLBACK_MIRRORS = (
    "de1.api.radio-browser.info",
    "fi1.api.radio-browser.info",
    "at1.api.radio-browser.info",
)
CACHE_TTL_SECONDS = 24 * 3600
MAX_API_RESPONSE_BYTES = 12 * 1024 * 1024
DISCOVERY_TIMEOUT_SECONDS = 6.0
MAX_CATALOG_STATIONS = 6000
MAX_CONTINENT_COUNTRIES = 60
PER_COUNTRY_LIMIT = 250
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_MIRROR_RE = re.compile(r"[a-z0-9-]{1,63}\.api\.radio-browser\.info")


def _is_radio_browser_host(host: str) -> bool:
    """Only Radio Browser API servers (the first request and every redirect hop)."""
    return _MIRROR_RE.fullmatch(host) is not None


class RadioBrowserClient:
    def __init__(self, cache_path: Path | None = None) -> None:
        self._cache_path = cache_path or (cache_dir() / "stations_cache.json")
        self._mirrors: list[str] = []
        self._active_mirror: str | None = None

    @property
    def cache_path(self) -> Path:
        return self._cache_path

    def discover_mirrors(self) -> list[str]:
        if self._mirrors:
            return self._mirrors
        found: list[str] = []

        def lookup() -> None:
            # Reverse DNS of the round-robin answers; only *.api.radio-browser.info names count.
            try:
                infos = socket.getaddrinfo("all.api.radio-browser.info", 443, type=socket.SOCK_STREAM)
                ips = list(dict.fromkeys(info[4][0] for info in infos))[:4]
                for ip in ips:
                    try:
                        host, _, _ = socket.gethostbyaddr(ip)
                    except OSError:
                        continue
                    host = host.rstrip(".").lower()
                    if (
                        len(host) <= 253
                        and _MIRROR_RE.fullmatch(host)
                        and host not in found
                    ):
                        found.append(host)
            except (OSError, UnicodeError):
                pass

        # getaddrinfo/gethostbyaddr have no timeout of their own: bound the whole discovery.
        worker = threading.Thread(target=lookup, name="erm-mirrors", daemon=True)
        worker.start()
        worker.join(DISCOVERY_TIMEOUT_SECONDS)
        discovered = [] if worker.is_alive() else list(found)
        pool = list(dict.fromkeys([*discovered, *FALLBACK_MIRRORS]))
        random.shuffle(pool)
        self._mirrors = pool
        return pool

    def _get_json(self, path_and_query: str, timeout: float = 16.0) -> list | dict | None:
        mirrors = self.discover_mirrors()
        ordered = (
            [self._active_mirror] + [m for m in mirrors if m != self._active_mirror]
            if self._active_mirror
            else list(mirrors)
        )
        for host in ordered:
            if not host or not _MIRROR_RE.fullmatch(host):
                continue
            url = f"https://{host}{path_and_query}"
            try:
                raw = net.fetch(
                    url,
                    headers={"Accept": "application/json"},
                    max_bytes=MAX_API_RESPONSE_BYTES,
                    timeout=timeout,
                    allow_host=_is_radio_browser_host,
                )
                parsed = json.loads(raw.decode("utf-8"))
            except (net.FetchError, ValueError, RecursionError):
                continue
            self._active_mirror = host
            return parsed
        return None

    def load_cached_catalog(self, *, allow_stale: bool = False) -> tuple[list[RadioStation], bool]:
        raw = read_json_file(self._cache_path, max_bytes=MAX_JSON_BYTES)
        if not isinstance(raw, dict):
            return ([], False)
        saved_at = raw.get("saved_at", 0)
        items = raw.get("stations")
        if not isinstance(items, list):
            return ([], False)
        saved = finite_float(saved_at) if not isinstance(saved_at, str) else None
        fresh = saved is not None and (time.time() - saved) < CACHE_TTL_SECONDS
        if not fresh and not allow_stale:
            return ([], False)
        stations: list[RadioStation] = []
        for entry in items[:MAX_CATALOG_STATIONS]:
            st = RadioStation.from_api_dict(entry)
            if st is not None:
                stations.append(st)
        return (stations, fresh)

    def save_cached_catalog(self, stations: list[RadioStation]) -> None:
        payload = {
            "saved_at": int(time.time()),
            "stations": [st.to_dict() for st in stations],
        }
        try:
            atomic_write_json(self._cache_path, payload, mode=0o600)
        except OSError:
            pass

    def fetch_world_catalog(self, geo_limit: int = 4500, top_limit: int = 1000) -> list[RadioStation]:
        geo_raw = self._get_json(
            f"/json/stations/search?has_geo_info=true&hidebroken=true&order=votes&reverse=true&limit={geo_limit}",
            timeout=22.0,
        )
        if not isinstance(geo_raw, list):
            return []
        top_raw = self._get_json(
            f"/json/stations/search?hidebroken=true&order=clickcount&reverse=true&limit={top_limit}",
            timeout=12.0,
        )
        seen: set[str] = set()
        stations: list[RadioStation] = []
        # a mirror that ignores limit= must not flood memory: take at most what was asked for
        for raw_list in (geo_raw[:geo_limit], top_raw[:top_limit] if isinstance(top_raw, list) else ()):
            for entry in raw_list:
                st = RadioStation.from_api_dict(entry)
                if st is None or st.uuid in seen:
                    continue
                seen.add(st.uuid)
                stations.append(st)
        stations.sort(key=lambda s: (-s.votes, -s.click_count, s.name.lower()))
        if stations:
            self.save_cached_catalog(stations)
        return stations

    def fetch_continent(self, continent: str, *, per_country: int = PER_COUNTRY_LIMIT,
                        progress: Callable[[int, int], None] | None = None,
                        cancel: threading.Event | None = None) -> list[RadioStation]:
        """The stations of one continent, country by country (``bycountrycodeexact``, at most
        ``MAX_CONTINENT_COUNTRIES`` countries, ``per_country`` best-voted each). Empty when offline."""
        countries = continent_countries(continent)
        limit = max(1, min(int(per_country), 500))
        seen: set[str] = set()
        out: list[RadioStation] = []
        answered = 0
        for i, cc in enumerate(countries):
            if cancel is not None and cancel.is_set():
                return []
            if progress is not None:
                progress(i, len(countries))
            qs = urllib.parse.urlencode({"hidebroken": "true", "order": "votes", "reverse": "true", "limit": str(limit)})
            raw = self._get_json(f"/json/stations/bycountrycodeexact/{cc}?{qs}", timeout=12.0)
            if not isinstance(raw, list):
                continue
            answered += 1
            for entry in raw[:limit]:
                st = RadioStation.from_api_dict(entry)
                if st is not None and st.uuid not in seen:
                    seen.add(st.uuid)
                    out.append(st)
        if progress is not None:
            progress(len(countries), len(countries))
        return out if answered else []

    def search_remote(self, query: str, *, tag: str | None = None, limit: int = 60) -> list[RadioStation]:
        q = query.strip()
        if not q:
            return []
        capped_limit = max(1, min(limit, 100))
        params = {
            "hidebroken": "true",
            "order": "votes",
            "reverse": "true",
            "limit": str(capped_limit),
            "name": q,
        }
        if tag and tag != "all":
            params["tag"] = tag
        qs = urllib.parse.urlencode(params)
        raw = self._get_json(f"/json/stations/search?{qs}", timeout=10.0)
        out: list[RadioStation] = []
        seen: set[str] = set()
        if isinstance(raw, list):
            for entry in raw[:capped_limit]:
                st = RadioStation.from_api_dict(entry)
                if st is not None and st.uuid not in seen:
                    seen.add(st.uuid)
                    out.append(st)

        # Fallback tag search when name lookup returns few hits (finds genres, cities, styles)
        if len(out) < 10 and (not tag or tag == "all"):
            tag_params = {
                "hidebroken": "true",
                "order": "votes",
                "reverse": "true",
                "limit": str(max(10, capped_limit - len(out))),
                "tag": q.lower(),
            }
            tag_raw = self._get_json(f"/json/stations/search?{urllib.parse.urlencode(tag_params)}", timeout=8.0)
            if isinstance(tag_raw, list):
                for entry in tag_raw[: int(tag_params["limit"])]:
                    st = RadioStation.from_api_dict(entry)
                    if st is not None and st.uuid not in seen:
                        seen.add(st.uuid)
                        out.append(st)
        return out

    def report_click(self, uuid: str) -> None:
        # only real Radio Browser station UUIDs (never custom, starter, topic or imported ids)
        if not isinstance(uuid, str) or not _UUID_RE.fullmatch(uuid):
            return
        safe_id = urllib.parse.quote(uuid, safe="")
        self._get_json(f"/json/url/{safe_id}", timeout=5.0)


# Countries that span two continents: fetched for both, split per station by continent_for_station.
TRANSCONTINENTAL = {"RU": ("europe", "asia")}


def continent_countries(continent: str) -> list[str]:
    """The country codes ``fetch_continent`` asks for (Russia for Europe and Asia)."""
    from .continents import COUNTRY_TO_CONTINENT
    ccs = {cc for cc, cid in COUNTRY_TO_CONTINENT.items() if cid == continent}
    ccs |= {cc for cc, conts in TRANSCONTINENTAL.items() if continent in conts}
    return sorted(ccs)[:MAX_CONTINENT_COUNTRIES]


def _station_rank(st: RadioStation) -> tuple:
    return (-st.votes, -st.click_count, st.name.lower())


def fair_quotas(sizes: dict[str, int], cap: int) -> dict[str, int]:
    """Max-min fair split of ``cap`` slots: a group never gets more than it has, small groups keep
    everything, the rest share what is left equally (water filling). Sum <= cap."""
    quota = {g: 0 for g in sizes}
    open_groups = sorted((g for g in sizes if sizes[g] > 0), key=lambda g: (sizes[g], g))
    room = max(0, cap)
    while open_groups and room > 0:
        share = room // len(open_groups)
        if share == 0:                         # fewer slots than groups: the largest groups get one each
            for g in sorted(open_groups, key=lambda g: (-sizes[g], g))[:room]:
                quota[g] += 1
            break
        smallest = open_groups[0]
        if sizes[smallest] - quota[smallest] <= share:
            take = sizes[smallest] - quota[smallest]
            quota[smallest] += take
            room -= take
            open_groups.pop(0)
            continue
        for g in open_groups:
            quota[g] += share
        room -= share * len(open_groups)
        open_groups = [g for g in open_groups if quota[g] < sizes[g]]
    return quota


def merge_continent(base: list[RadioStation], fresh: list[RadioStation], continent: str,
                    cap: int = MAX_CATALOG_STATIONS) -> list[RadioStation]:
    """The directory with ``continent``'s stations replaced by ``fresh`` (the others kept). Never more
    than ``cap`` stations: when the total would pass it, every continent gets a fair share (max-min) and
    keeps its best-voted stations, so an update can neither starve another continent nor be starved."""
    from .continents import continent_for_station

    def cont(st: RadioStation) -> str:
        return continent_for_station(st.country_code, st.lat, st.lon)

    groups: dict[str, list[RadioStation]] = {}
    seen: set[str] = set()
    for st in [s for s in fresh if cont(s) == continent] + [s for s in base if cont(s) != continent]:
        if st.uuid not in seen:
            seen.add(st.uuid)
            groups.setdefault(cont(st), []).append(st)
    quotas = fair_quotas({g: len(v) for g, v in groups.items()}, cap)
    merged: list[RadioStation] = []
    for g, members in groups.items():
        members.sort(key=_station_rank)
        merged += members[: quotas[g]]
    merged.sort(key=_station_rank)
    return merged
