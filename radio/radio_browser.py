"""Radio Browser API client with DNS mirror discovery, failover, and 24h disk cache."""

from __future__ import annotations

import http.client
import json
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .paths import MAX_JSON_BYTES, atomic_write_json, cache_dir, read_json_file
from .station import RadioStation

USER_AGENT = "EarthRadioMap/0.3.0 (Omarchy Plugin; https://github.com/uBruckhaus/omarchy-earth-radio-map)"
FALLBACK_MIRRORS = (
    "de1.api.radio-browser.info",
    "fi1.api.radio-browser.info",
    "at1.api.radio-browser.info",
)
CACHE_TTL_SECONDS = 24 * 3600
MAX_API_RESPONSE_BYTES = 12 * 1024 * 1024


class _RadioBrowserRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects only over HTTPS to *.api.radio-browser.info."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urllib.parse.urlparse(newurl)
        host = (dest.hostname or "").rstrip(".").lower()
        if dest.scheme.lower() != "https" or not host.endswith(".api.radio-browser.info"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_API_OPENER = urllib.request.build_opener(_RadioBrowserRedirectHandler())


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
        discovered: list[str] = []
        try:
            infos = socket.getaddrinfo("all.api.radio-browser.info", 443, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(info[4][0] for info in infos))[:4]
            for ip in ips:
                try:
                    host, _, _ = socket.gethostbyaddr(ip)
                    host = host.rstrip(".").lower()
                    if host.endswith(".api.radio-browser.info") and host not in discovered:
                        discovered.append(host)
                except OSError:
                    continue
        except OSError:
            pass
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
            if not host or not host.endswith(".api.radio-browser.info"):
                continue
            url = f"https://{host}{path_and_query}"
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
            deadline = time.monotonic() + timeout
            try:
                with _API_OPENER.open(req, timeout=timeout) as resp:
                    if resp.status != 200:
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    exceeded = False
                    while True:
                        if time.monotonic() > deadline:
                            exceeded = True
                            break
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_API_RESPONSE_BYTES:
                            exceeded = True
                            break
                        chunks.append(chunk)
                    if exceeded:
                        continue
                    parsed = json.loads(b"".join(chunks).decode("utf-8"))
                    self._active_mirror = host
                    return parsed
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                ValueError,
                RecursionError,
            ):
                continue
        return None

    def load_cached_catalog(self, *, allow_stale: bool = False) -> tuple[list[RadioStation], bool]:
        raw = read_json_file(self._cache_path, max_bytes=MAX_JSON_BYTES)
        if not isinstance(raw, dict):
            return ([], False)
        saved_at = raw.get("saved_at", 0)
        items = raw.get("stations")
        if not isinstance(items, list):
            return ([], False)
        fresh = isinstance(saved_at, (int, float)) and (time.time() - float(saved_at)) < CACHE_TTL_SECONDS
        if not fresh and not allow_stale:
            return ([], False)
        stations: list[RadioStation] = []
        for entry in items:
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
        for raw_list in (geo_raw, top_raw if isinstance(top_raw, list) else ()):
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
            for entry in raw:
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
                for entry in tag_raw:
                    st = RadioStation.from_api_dict(entry)
                    if st is not None and st.uuid not in seen:
                        seen.add(st.uuid)
                        out.append(st)
        return out

    def report_click(self, uuid: str) -> None:
        if not uuid or uuid.startswith("seed-") or uuid.startswith("custom-"):
            return
        safe_id = urllib.parse.quote(uuid, safe="")
        self._get_json(f"/json/url/{safe_id}", timeout=5.0)
