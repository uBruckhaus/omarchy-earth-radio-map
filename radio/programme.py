"""Programme guide: registry, station matching, provider adapters and the guide cache (SPEC §6, §9).

Sources, first match wins:

1. The curated registry ``radio/data/programme_sources.json`` (shared with Maprisma Radio): its
   ``matching`` rules map a radio-browser station (stream host + path, normalized name + country,
   homepage host) to a provider and its parameters. Dropping a provider block from the registry
   switches that provider off; nothing else needs to change.
2. Provider adapters: RadioDNS SPI programme information (``pi_url`` from the registry only; no
   homepage probe, no DNS look-ups), BBC RMS JSON, ORF audioapi JSON and AzuraCast (the station's
   own https stream host only, also as the registry's generic probe for unmatched stations).
3. Otherwise there is no guide (the normal case).

Every request goes through :func:`radio.net.fetch` (public IPs only, pinned connections, one
deadline, 1 MiB cap) with ``allow_host`` limited to the provider's hosts; SPI and AzuraCast only
follow redirects to the same host. The HTTP status is classified before anything is parsed, XML goes
through the safe parser (DOCTYPE / ENTITY refused), and every remote string becomes plain text
(tags stripped, entities decoded once, control characters dropped, capped). Data is shown unaltered
otherwise and only cached locally (``programme_cache.json``, 0600, atomic, at most 4 MiB and 64
stations). Fetches happen only on a user action (the Programme dialog, an Ask).
"""

from __future__ import annotations

import datetime as _dt
import html
import json
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import net
from .continents import CONTINENT_IDS, COUNTRY_TO_CONTINENT
from .paths import atomic_write_bytes, cache_dir, read_json_file
from .schedules import local_zone, resolve_local
from .station import RadioStation, sanitize_text

__all__ = [
    "DayGuide",
    "GuideSource",
    "ProgrammeItem",
    "ProgrammeService",
    "Registry",
    "clean_text",
    "load_registry",
    "normalize_name",
]

REGISTRY_PATH = Path(__file__).resolve().parent / "data" / "programme_sources.json"
MAX_REGISTRY_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_CACHE_BYTES = 4 * 1024 * 1024
MAX_CACHE_STATIONS = 64
MAX_ITEMS_PER_FILE = 400
MAX_TITLE = 200
MAX_DESC = 600
MAX_DAYS = 7                       # Today + 6
FETCH_TIMEOUT = 8.0
TTL_TODAY = 30 * 60
TTL_OTHER_DAY = 6 * 3600
TTL_NEGATIVE = 6 * 3600
TTL_PROBE_NEGATIVE = 7 * 86400
MAX_PROGRAMME_SEC = 24 * 3600
USER_AGENT = "EarthRadioMap/0.7 (programme guide)"
PER_HOST_PARALLEL = 4
MAX_FILES_PER_ASK = 60

_UTC = _dt.timezone.utc
_NOISE = frozenset(
    "mp3 aac aacp opus ogg flac hls hd hq low mid high adaptive stream live https http".split()
) | frozenset("24 32 48 56 64 96 112 128 160 192 256 320".split())
_BITRATE_RE = re.compile(r"\d+(k|kbps|kbit|kbits)")
_KEY_RE = re.compile(r"[a-z0-9_]{1,64}")
_PARAM_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
# A value substituted into a URL template: no ":" (port), "/" , "?", "#", "%" or "..".
_URL_PARAM_RE = re.compile(r"(?!.*\.\.)[A-Za-z0-9_.-]{1,80}")
_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
# Filled in by the code, never by a station's params.
RESERVED_TOKENS = frozenset({"date", "date_iso", "from_utc", "to_utc", "offset"})
PROVIDER_TYPES = frozenset({"spi", "bbc_rms", "orf_audioapi", "azuracast", "abc_au", "npr_composer"})
# URL = provider url_template + station params
TEMPLATE_TYPES = frozenset({"bbc_rms", "orf_audioapi", "abc_au", "npr_composer"})
# Files per day of the STATION's zone (params.timezone, required)
STATION_ZONE_TYPES = frozenset({"abc_au", "npr_composer"})
ABC_MAX_PAGES = 4                  # 100 items each; a network day has ~30
# AzuraCast's public stream path; a code constant (never taken from a downloaded list).
AZURACAST_PROBE_RE = re.compile(r"/listen/([A-Za-z0-9_-]{1,64})/")
_DURATION_RE = re.compile(r"P(?:(\d{1,3})D)?(?:T(?:(\d{1,4})H)?(?:(\d{1,5})M)?(?:(\d{1,6})(?:\.\d+)?S)?)?")
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|tr|blockquote)\b[^<>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^<>]*>")
_DATE_ONLY_RE = re.compile(r"\d{2}/\d{2}/\d{4}( \d{2}:\d{2} \w+)?")
_TVA_RE = re.compile(r"urn:tva:metadata:cs:ContentCS:\d{4}:([0-9.]{1,20})")
GENRES = (
    "news", "science", "jazz", "classical", "pop", "rock", "electronic", "talk", "sport", "culture",
    "comedy", "children", "documentary", "religion", "music", "drama", "literature", "politics",
    "economy", "history",
)
# Source line for the ARD broadcasters (by SPI host), "Programme data: ARD (WDR)".
ARD_BROADCASTERS = {
    "dewdr.radiodns.ard.de": "WDR", "deswr.radiodns.ard.de": "SWR", "debr.radiodns.ard.de": "BR",
    "dehr.radiodns.ard.de": "hr", "demdr.radiodns.ard.de": "MDR", "derbb.radiodns.ard.de": "rbb",
    "desr.radiodns.ard.de": "SR", "derb.radiodns.ard.de": "Radio Bremen",
}


# --------------------------------------------------------------------------- text helpers


def fold(text: str) -> str:
    """Lower-case, accents dropped (NFKD minus combining marks), ß -> ss."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower().replace("ß", "ss")


def normalize_name(name: str) -> str:
    """Registry ``matching.2_name``: folded, non [a-z0-9] runs -> one space, trailing noise dropped."""
    n = unicodedata.normalize("NFKD", name if isinstance(name, str) else "")
    n = "".join(c for c in n if not unicodedata.combining(c)).lower()
    tokens = re.sub(r"[^a-z0-9]+", " ", n).split()
    while tokens and (tokens[-1] in _NOISE or _BITRATE_RE.fullmatch(tokens[-1])):
        tokens.pop()
    return " ".join(tokens)


def clean_text(value: Any, cap: int, *, multiline: bool = False) -> str:
    """Remote text as inert plain text: tags stripped, entities decoded once, control characters
    dropped, whitespace collapsed (single line breaks kept when ``multiline``), capped."""
    if not isinstance(value, str) or not value:
        return ""
    text = value[: cap * 20 + 2000]
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    # escaped markup ("&lt;img src=…&gt;", common in JSON feeds) must not come back as markup
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for ch in text:
        code = ord(ch)
        if ch == "\n":
            out.append("\n" if multiline else " ")
        elif ch == "\t" or code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            out.append(" ")
        elif 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069 or code in (0x200E, 0x200F):
            continue                       # bidi controls
        else:
            out.append(ch)
    lines = [" ".join(line.split()) for line in "".join(out).split("\n")]
    text = "\n".join(line for line in lines if line) if multiline else " ".join(lines)
    text = text.strip()
    if len(text) > cap:
        text = text[: cap - 1].rstrip() + "…"
    return text


def _host_ok(host: str, entries: Iterable[str]) -> bool:
    return any((e.startswith(".") and host.endswith(e)) or host == e for e in entries)


_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_PUBLIC_HOST_RE = re.compile(rf"(?:{_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,59}})")


_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan")


def public_host(host: Any) -> bool:
    """A plain public DNS name: at least two labels, an alphabetic (or punycode) top level, so no IP
    address, no "localhost", no local-only name (.local, .lan, .internal, .home.arpa), no port or user part."""
    return (isinstance(host, str) and len(host) <= 253 and _PUBLIC_HOST_RE.fullmatch(host) is not None
            and not host.endswith(_LOCAL_SUFFIXES))


def safe_https_url(url: Any, hosts: Iterable[str]) -> bool:
    """https on one of ``hosts``, no user info, no port other than 443, no whitespace or controls."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 0x20 for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and "@" not in parts.netloc and port in (None, 443)
            and public_host(host) and host in set(hosts))


def url_template_ok(template: Any, hosts: Iterable[str], tokens: Iterable[str] | None = None) -> bool:
    """A URL template: ``{name}`` tokens (``[A-Za-z0-9_]``) only in the path or query, never in the
    scheme or host part, no stray braces, no fragment; with the tokens filled it must be a
    :func:`safe_https_url` on ``hosts``. ``tokens``: the only token names allowed (None = any)."""
    if not isinstance(template, str) or "#" in template or len(template) > 1024:
        return False
    rest = _TOKEN_RE.sub("", template)
    if "{" in rest or "}" in rest:
        return False
    if tokens is not None and not set(_TOKEN_RE.findall(template)) <= set(tokens):
        return False
    try:
        parts = urlsplit(template)
    except ValueError:
        return False
    if "{" in parts.scheme or "{" in parts.netloc:
        return False
    return safe_https_url(_TOKEN_RE.sub("x", template), hosts)


def zone_or_none(name: Any) -> _dt.tzinfo | None:
    if not isinstance(name, str) or not name or len(name) > 64:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def fill_template(template: str, values: dict[str, Any]) -> str:
    """One pass over the ``{name}`` tokens (a filled value is never expanded again); unknown tokens stay."""
    return _TOKEN_RE.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), template)


def _url_host(url: Any) -> str:
    if not isinstance(url, str) or len(url) > 2048:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


# --------------------------------------------------------------------------- registry


@dataclass(frozen=True)
class Provider:
    id: str
    type: str                     # spi | bbc_rms | orf_audioapi | azuracast | abc_au | npr_composer
    label: str
    hosts: tuple[str, ...]
    url_template: str
    file_timezone: str
    days_ahead: int
    days_back: int
    probe: bool = False           # AzuraCast only: probe unknown /listen/<shortcode>/ streams (bundled only)
    origin: str = ""              # the id in its list ("bbc_rms"); ``id`` may carry a continent prefix

    @property
    def base_id(self) -> str:
        return self.origin or self.id

    @property
    def zone(self) -> _dt.tzinfo:
        try:
            return ZoneInfo(self.file_timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return _UTC


@dataclass(frozen=True)
class RegStation:
    key: str
    names: tuple[str, ...]
    country: str
    homepage_hosts: tuple[str, ...]
    stream_hosts: tuple[str, ...]
    stream_path_contains: tuple[str, ...]
    provider: str
    params: dict = field(hash=False, compare=False)
    continent: str = ""           # the registry's "continent" field, else from the country

    @property
    def display_name(self) -> str:
        return self.names[0] if self.names else self.key


@dataclass(frozen=True)
class GuideSource:
    """A resolved guide for one station: which provider, how to build each file's URL."""
    key: str                      # registry key or "azuracast:<host>:<shortcode>"
    provider: Provider
    params: dict = field(hash=False, compare=False)
    name: str = ""
    probed: bool = False          # AzuraCast probe (no registry entry): negative answers cached 7 days

    @property
    def source_label(self) -> str:
        label = self.provider.label
        if self.provider.base_id == "ard_spi":
            who = ARD_BROADCASTERS.get(_url_host(self.params.get("pi_url")), "")
            return f"{label} ({who})" if who else label
        if self.provider.type == "azuracast":
            host = self.params.get("host", "")
            return f"{label} ({host})" if host else label
        return label

    def url_for(self, day: _dt.date) -> str:
        p = self.provider
        if p.type == "spi":
            return fill_template(str(self.params.get("pi_url", "")), {"date": day.strftime("%Y%m%d")})
        if p.type == "azuracast":
            return f"https://{self.params['host']}/api/station/{self.params['shortcode']}/schedule"
        return fill_template(p.url_template, {**self.params, **self.code_values(day)})

    def code_values(self, day: _dt.date, offset: int = 0) -> dict[str, str]:
        """The tokens the code fills (RESERVED_TOKENS); they win over any station param."""
        values = {"date": day.strftime("%Y%m%d"), "date_iso": day.isoformat(), "offset": str(max(0, offset))}
        if self.provider.type == "abc_au":
            start, end = self.day_window(day)
            values["from_utc"] = _dt.datetime.fromtimestamp(start, _UTC).strftime("%Y-%m-%dT%H:%M:%S")
            values["to_utc"] = _dt.datetime.fromtimestamp(end, _UTC).strftime("%Y-%m-%dT%H:%M:%S")
        return values

    def page_url(self, day: _dt.date, offset: int) -> str:
        """``url_for`` with a result offset (ABC search pages)."""
        return fill_template(self.provider.url_template, {**self.params, **self.code_values(day, offset)})

    @property
    def zone(self) -> _dt.tzinfo:
        """The zone the provider's files are cut in: the station's own (``params.timezone``) for
        "file_timezone": "station" providers, else the provider's."""
        if self.provider.file_timezone == "station":
            zone = zone_or_none(self.params.get("timezone"))
            if zone is not None:
                return zone
        return self.provider.zone

    def day_window(self, day: _dt.date) -> tuple[int, int]:
        """[day 00:00, next day 00:00) in the file zone, as epochs."""
        nxt = day + _dt.timedelta(days=1)
        return resolve_local(day, 0, 0, self.zone), resolve_local(nxt, 0, 0, self.zone)

    def allowed_host(self) -> str:
        """The one host this source's requests (and their redirects) may reach."""
        if self.provider.type == "azuracast":
            return str(self.params.get("host", ""))
        return _url_host(self.url_for(_dt.date(2026, 1, 1)))


class Registry:
    def __init__(self, raw: Any) -> None:
        self.providers: dict[str, Provider] = {}
        self.stations: list[RegStation] = []
        self.genre_tva: dict[str, str] = {}
        self.genre_orf: dict[str, str] = {}
        self.genre_keywords: dict[str, tuple[str, ...]] = {}
        self.problems: list[str] = []
        if not isinstance(raw, dict):
            return
        for pid, p in (raw.get("providers") or {}).items():
            prov = self._provider(pid, p)
            if prov is not None:
                self.providers[pid] = prov
        for s in raw.get("stations") or []:
            st = self._station(s)
            if st is not None:
                self.stations.append(st)
        gm = raw.get("genre_map") if isinstance(raw.get("genre_map"), dict) else {}
        for code, genre in (gm.get("tva_content_cs") or {}).items():
            if isinstance(code, str) and genre in GENRES:
                self.genre_tva[code] = genre
        for word, genre in (gm.get("orf_ressort") or {}).items():
            if isinstance(word, str) and genre in GENRES:
                self.genre_orf[word.lower()] = genre
        for genre, words in (gm.get("label_keywords") or {}).items():
            if genre in GENRES and isinstance(words, list):
                self.genre_keywords[genre] = tuple(fold(w) for w in words if isinstance(w, str) and w)
        self._by_key = {s.key: s for s in self.stations}
        self._alias: dict[tuple[str, str], str] = {}
        for s in self.stations:
            for a in s.names:
                k = (normalize_name(a), s.country)
                if k[0] and k not in self._alias:
                    self._alias[k] = s.key

    # -- validation -------------------------------------------------------------------------------
    def _provider(self, pid: Any, p: Any) -> Provider | None:
        if not isinstance(pid, str) or not _KEY_RE.fullmatch(pid) or not isinstance(p, dict):
            return None
        ptype = p.get("type")
        if ptype not in PROVIDER_TYPES:
            self.problems.append(f"provider {pid}: unknown type")
            return None
        raw_hosts = p.get("hosts") if isinstance(p.get("hosts"), list) else []
        hosts = tuple(h for h in raw_hosts[:32] if public_host(h))
        if len(hosts) != len(raw_hosts[:32]):
            self.problems.append(f"provider {pid}: host dropped (not a public DNS name)")
        template = p.get("url_template") if isinstance(p.get("url_template"), str) else ""
        if ptype in TEMPLATE_TYPES:
            if not url_template_ok(template, hosts):
                self.problems.append(f"provider {pid}: url_template not allowed")
                return None
        if ptype != "azuracast" and not hosts:
            return None
        # Only a bundled AzuraCast provider may switch the stream probe on (the downloaded lists never
        # carry "probe", radio/guides.py); the path pattern itself is AZURACAST_PROBE_RE.
        probe = isinstance(p.get("probe"), dict) and bool(p["probe"].get("stream_path_regex"))

        def num(key: str, default: int) -> int:
            v = p.get(key)
            return max(0, min(MAX_DAYS - 1 if key == "days_ahead" else 30, v)) if isinstance(v, int) else default

        return Provider(
            id=pid, type=ptype, label=sanitize_text(p.get("label"), 40) or pid, hosts=hosts,
            url_template=template, file_timezone=str(p.get("file_timezone") or "UTC"),
            days_ahead=num("days_ahead", 1), days_back=num("days_back", 1),
            probe=ptype == "azuracast" and probe, origin=pid.split("__", 1)[1] if "__" in pid else pid,
        )

    def _station(self, s: Any) -> RegStation | None:
        if not isinstance(s, dict):
            return None
        key, pid = s.get("key"), s.get("provider")
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key) or pid not in self.providers:
            return None
        prov = self.providers[pid]
        params = s.get("params") if isinstance(s.get("params"), dict) else {}
        clean: dict[str, str] = {}
        for k, v in params.items():
            if isinstance(k, str) and isinstance(v, str) and len(v) <= 300:
                clean[k] = v
        if RESERVED_TOKENS & set(clean):
            self.problems.append(f"station {key}: params may not set {sorted(RESERVED_TOKENS & set(clean))}")
            return None
        # Every URL in params must point at one of the provider's hosts (https only); its only
        # token is {date}, filled by the code.
        for k, v in clean.items():
            if k.endswith("url"):
                allowed = prov.hosts if prov.type != "azuracast" else (clean.get("host", ""),)
                if not url_template_ok(v, allowed, tokens=("date",)):
                    self.problems.append(f"station {key}: {k} not allowed")
                    return None
        if prov.type == "spi" and "pi_url" not in clean:
            return None
        if prov.type in TEMPLATE_TYPES:
            needed = set(_TOKEN_RE.findall(prov.url_template)) - RESERVED_TOKENS
            if any(not _URL_PARAM_RE.fullmatch(clean.get(n, "")) for n in needed):
                self.problems.append(f"station {key}: url parameter missing or not allowed")
                return None
        if prov.type in STATION_ZONE_TYPES and zone_or_none(clean.get("timezone")) is None:
            self.problems.append(f"station {key}: no valid timezone")
            return None
        if prov.type == "abc_au" and not _URL_PARAM_RE.fullmatch(clean.get("service_id", "")):
            return None
        if prov.type == "azuracast" and not (public_host(clean.get("host", ""))
                                             and _URL_PARAM_RE.fullmatch(clean.get("shortcode", ""))):
            return None
        match = s.get("match") if isinstance(s.get("match"), dict) else {}

        def strs(v: Any) -> tuple[str, ...]:
            return tuple(x.lower() for x in (v or []) if isinstance(x, str) and x)

        names = tuple(sanitize_text(n, 80) for n in (s.get("names") or []) if isinstance(n, str))
        country = str(s.get("country") or "").upper()[:2]
        continent = s.get("continent") if s.get("continent") in CONTINENT_IDS else COUNTRY_TO_CONTINENT.get(country, "")
        return RegStation(
            key=key, names=tuple(n for n in names if n), country=country,
            homepage_hosts=strs(match.get("homepage_hosts")), stream_hosts=strs(match.get("stream_hosts")),
            stream_path_contains=strs(match.get("stream_path_contains")), provider=pid, params=clean,
            continent=continent,
        )

    # -- look-ups ---------------------------------------------------------------------------------
    def by_key(self, key: str) -> RegStation | None:
        return self._by_key.get(key)

    def source_for_key(self, key: str) -> GuideSource | None:
        st = self._by_key.get(key)
        if st is None:
            return None
        return GuideSource(st.key, self.providers[st.provider], st.params, st.display_name)

    def match_stream(self, urls: Iterable[str]) -> str | None:
        best: dict[str, int] = {}
        for u in urls:
            if not u:
                continue
            try:
                parts = urlsplit(u)
            except ValueError:
                continue
            host = (parts.hostname or "").lower()
            path = parts.path.lower() + "/"
            for s in self.stations:
                if not _host_ok(host, s.stream_hosts):
                    continue
                toks = s.stream_path_contains
                length = max([len(t) for t in toks if t in path], default=(0 if not toks else -1))
                if length >= 0 and length > best.get(s.key, -1):
                    best[s.key] = length
        if not best:
            return None
        top = max(best.values())
        keys = [k for k, v in best.items() if v == top]
        return keys[0] if len(keys) == 1 else None

    def match_name(self, name: str, country: str) -> str | None:
        n = normalize_name(name)
        if not n:
            return None
        cc = (country or "").upper()
        found = {k for (a, c), k in self._alias.items() if a == n and (not c or not cc or c == cc)}
        return found.pop() if len(found) == 1 else None

    def match_homepage(self, homepage: str) -> str | None:
        host = _url_host(homepage)
        for prefix in ("www.", "www1."):
            if host.startswith(prefix):
                host = host[len(prefix):]
                break
        if not host:
            return None
        hits = [s.key for s in self.stations
                if any(host == h or host.endswith("." + h) for h in s.homepage_hosts)]
        return hits[0] if len(hits) == 1 else None

    def match(self, station: RadioStation) -> GuideSource | None:
        """The guide source for a radio-browser station (rules 1-4 of ``matching``), or None."""
        key = self.match_stream([station.stream_url])
        if key is None:
            for name in dict.fromkeys(n for n in (station.name, station.custom_name) if n):
                key = self.match_name(name, station.country_code)
                if key:
                    break
        if key is None:
            key = self.match_homepage(station.homepage)
        if key is not None:
            return self.source_for_key(key)
        return self.azuracast_probe(station.stream_url)

    def azuracast_probe(self, stream_url: str) -> GuideSource | None:
        prov = next((p for p in self.providers.values() if p.type == "azuracast" and p.probe), None)
        if prov is None or not isinstance(stream_url, str) or not stream_url.startswith("https://"):
            return None
        try:
            parts = urlsplit(stream_url)
            port = parts.port
        except ValueError:
            return None
        host = (parts.hostname or "").lower().rstrip(".")
        if port not in (None, 443) or not public_host(host):
            return None
        m = AZURACAST_PROBE_RE.match(parts.path)
        code = m.group(1) if m is not None and m.lastindex else ""
        if not _URL_PARAM_RE.fullmatch(code):
            return None
        params = {"host": host, "shortcode": code}
        return GuideSource(f"azuracast:{host}:{code}", prov, params, "", probed=True)

    def genres_for(self, *, codes: Iterable[str] = (), texts: Iterable[str] = (),
                   ressort: str = "") -> tuple[str, ...]:
        out: list[str] = []
        for code in codes:
            best = ""
            for prefix in self.genre_tva:
                if (code == prefix or code.startswith(prefix + ".")) and len(prefix) > len(best):
                    best = prefix
            if best and self.genre_tva[best] not in out:
                out.append(self.genre_tva[best])
        if ressort and self.genre_orf.get(ressort.lower()) and self.genre_orf[ressort.lower()] not in out:
            out.append(self.genre_orf[ressort.lower()])
        blob = " ".join(fold(t) for t in texts if t)
        if ressort:
            blob += " " + fold(ressort)
        if blob.strip():
            for genre, words in self.genre_keywords.items():
                if genre not in out and any(w in blob for w in words):
                    out.append(genre)
        return tuple(out[:5])

    def known_names(self, countries: Iterable[str] | None = None) -> list[tuple[str, str]]:
        """(display name, key) of the registry stations, optionally only these countries."""
        want = {c.upper() for c in countries} if countries is not None else None
        return [(s.display_name, s.key) for s in self.stations
                if want is None or s.country in want or not s.country]


@lru_cache(maxsize=4)
def _load_registry_cached(path: str) -> Registry:
    raw = read_json_file(Path(path), max_bytes=MAX_REGISTRY_BYTES)
    return Registry(raw)


def load_registry(path: Path | None = None) -> Registry:
    """A registry file as is, or (no path) the effective registry: the bundled one plus the installed,
    switched-on continent guide lists (radio/guides.py); rebuilt when the guide state changes."""
    if path is not None:
        return _load_registry_cached(str(path))
    from . import guides                       # local import: guides imports this module's helpers
    return _effective_registry_cached(guides.state_stamp())


@lru_cache(maxsize=2)
def _effective_registry_cached(stamp: tuple) -> Registry:
    from . import guides
    if stamp[1] == 0:                          # no guide list installed or switched off
        return _load_registry_cached(str(REGISTRY_PATH))
    bundled = read_json_file(REGISTRY_PATH, max_bytes=MAX_REGISTRY_BYTES)
    return Registry(guides.effective_raw(bundled, Path(stamp[0])))


# --------------------------------------------------------------------------- items + parsers


@dataclass(frozen=True)
class ProgrammeItem:
    id: str
    station_uuid: str
    start_utc: int
    end_utc: int
    title: str
    subtitle: str = ""
    description: str = ""
    genres: tuple[str, ...] = ()
    provider: str = ""

    @property
    def duration_min(self) -> int:
        return max(0, (self.end_utc - self.start_utc) // 60)

    def on_air(self, now: float) -> bool:
        return self.start_utc <= now < self.end_utc

    def to_cache(self) -> list:
        return [self.id, self.start_utc, self.end_utc, self.title, self.subtitle, self.description,
                list(self.genres)]

    @classmethod
    def from_cache(cls, raw: Any, provider: str, station_uuid: str = "") -> ProgrammeItem | None:
        if not isinstance(raw, list) or len(raw) != 7:
            return None
        pid, start, end, title, sub, desc, genres = raw
        if not (isinstance(pid, str) and isinstance(start, int) and isinstance(end, int)
                and isinstance(title, str) and isinstance(sub, str) and isinstance(desc, str)
                and isinstance(genres, list)):
            return None
        if isinstance(start, bool) or isinstance(end, bool) or not (0 < start < end <= start + MAX_PROGRAMME_SEC):
            return None
        return cls(pid[:240], station_uuid, start, end, title[:MAX_TITLE], sub[:MAX_TITLE], desc[:MAX_DESC],
                   tuple(g for g in genres if g in GENRES)[:5], provider)


class NoData(Exception):
    """The answer is fine but holds no programme data (wrong root, empty schedule, 404)."""


class _Cancelled(Exception):
    """A multi-page fetch stopped by the user."""


class ParseError(Exception):
    """The answer could not be read (malformed, hostile, wrong shape)."""


def parse_iso_instant(text: Any, zone: _dt.tzinfo = _UTC) -> int | None:
    if not isinstance(text, str) or not 10 <= len(text) <= 40:
        return None
    t = text.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    try:
        return int(dt.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def parse_duration(text: Any) -> int | None:
    """ISO 8601 duration (``PT5M``, ``PT3H45M``, ``PT1H0M0S``, ``P1D``) -> seconds; None when invalid."""
    if not isinstance(text, str) or not text.startswith("P") or text in ("P", "PT"):
        return None
    m = _DURATION_RE.fullmatch(text)
    if not m:
        return None
    d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _children(elem, name: str) -> list:
    return [c for c in elem if _local(c.tag) == name]


def _pick_lang(elems: list, lang: str) -> str:
    texts = []
    for e in elems:
        text = "".join(e.itertext())
        if text.strip():
            texts.append((e.get("{http://www.w3.org/XML/1998/namespace}lang") or "", text))
    for code, text in texts:
        if lang and code.lower().startswith(lang):
            return text
    return texts[0][1] if texts else ""


def _finish(items: list[ProgrammeItem], scope_end: int | None) -> list[ProgrammeItem]:
    """Missing ends -> the next start / scope end; drop bad times; sort; dedupe by id."""
    items.sort(key=lambda i: (i.start_utc, i.id))
    out: list[ProgrammeItem] = []
    seen: set[str] = set()
    for idx, it in enumerate(items):
        end = it.end_utc
        if end <= 0:
            nxt = next((n.start_utc for n in items[idx + 1:] if n.start_utc > it.start_utc), None)
            end = nxt or scope_end or 0
        if end <= it.start_utc or end - it.start_utc > MAX_PROGRAMME_SEC or it.id in seen:
            continue
        seen.add(it.id)
        out.append(ProgrammeItem(it.id, it.station_uuid, it.start_utc, end, it.title, it.subtitle,
                                 it.description, it.genres, it.provider))
        if len(out) >= MAX_ITEMS_PER_FILE:
            break
    return out


def parse_spi_pi(raw: bytes, registry: Registry, *, provider: str, zone: _dt.tzinfo = _UTC,
                 lang: str = "") -> list[ProgrammeItem]:
    """RadioDNS SPI programme information (both namespaces, root ``epg`` by local name)."""
    from .topic_search import parse_safe_xml   # the app's safe XML parser (DOCTYPE/ENTITY refused)
    try:
        root = parse_safe_xml(raw, max_bytes=MAX_RESPONSE_BYTES)
    except Exception as err:                    # ParseError, ValueError (hostile), expat errors
        raise ParseError(str(err)[:200]) from None
    if _local(root.tag) != "epg":
        raise NoData("not a programme information document")
    scope_end = None
    items: list[ProgrammeItem] = []
    for elem in root.iter():
        name = _local(elem.tag)
        if name == "scope" and scope_end is None:
            scope_end = parse_iso_instant(elem.get("stopTime"), zone)
        if name != "programme":
            continue
        times = [t for loc in _children(elem, "location") for t in _children(loc, "time")]
        if not times:
            continue
        start = parse_iso_instant(times[0].get("time"), zone)
        if start is None:
            continue
        dur = times[0].get("duration")
        secs = parse_duration(dur) if dur is not None else None
        if dur is not None and secs is None:
            continue                            # malformed / negative duration: drop
        end = start + secs if secs is not None else 0
        long_n = _pick_lang(_children(elem, "longName"), lang)
        medium_n = _pick_lang(_children(elem, "mediumName"), lang)
        short_n = _pick_lang(_children(elem, "shortName"), lang)
        title = clean_text(long_n or medium_n or short_n, MAX_TITLE)
        if not title:
            continue
        medium = clean_text(medium_n, MAX_TITLE)
        subtitle = medium if medium and medium != title and not title.startswith(medium) else ""
        desc = ""
        for md in _children(elem, "mediaDescription"):
            for tag in ("longDescription", "shortDescription"):
                found = _pick_lang(_children(md, tag), lang)
                if found:
                    desc = desc or found
                    break
        description = clean_text(desc, MAX_DESC, multiline=True)
        codes, labels = [], []
        for g in _children(elem, "genre"):
            m = _TVA_RE.fullmatch(g.get("href") or "")
            if m:
                codes.append(m.group(1))
            labels.append(clean_text("".join(g.itertext()), 60))
        crid = clean_text(elem.get("id") or "", 160) or clean_text(elem.get("shortId") or "", 40)
        if not crid:
            continue
        stamp = _dt.datetime.fromtimestamp(start, _UTC).strftime("%Y-%m-%dT%H:%MZ")
        genres = registry.genres_for(codes=codes, texts=labels + [title, subtitle])
        items.append(ProgrammeItem(f"{crid}@{stamp}", "", start, end, title, subtitle, description,
                                   genres, provider))
        if len(items) >= MAX_ITEMS_PER_FILE * 2:
            break
    return _finish(items, scope_end)


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as err:
        raise ParseError(str(err)[:200]) from None


def parse_bbc_rms(raw: bytes, registry: Registry) -> list[ProgrammeItem]:
    doc = _json(raw)
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, list):
        raise ParseError("no data array")
    items = []
    for d in data[: MAX_ITEMS_PER_FILE * 2]:
        if not isinstance(d, dict):
            continue
        start = parse_iso_instant(d.get("start"))
        end = parse_iso_instant(d.get("end"))
        if start is None:
            continue
        if end is None and isinstance(d.get("duration"), int) and not isinstance(d.get("duration"), bool):
            end = start + d["duration"]
        titles = d.get("titles") if isinstance(d.get("titles"), dict) else {}
        title = clean_text(titles.get("primary"), MAX_TITLE)
        pid = d.get("id")
        if not title or not isinstance(pid, str) or not _PARAM_RE.fullmatch(pid):
            continue
        subtitle = clean_text(titles.get("secondary"), MAX_TITLE)
        if not subtitle or _DATE_ONLY_RE.fullmatch(subtitle):
            subtitle = clean_text(titles.get("tertiary"), MAX_TITLE)
        syn = d.get("synopses") if isinstance(d.get("synopses"), dict) else {}
        desc = ""
        for key in ("medium", "short", "long"):
            if isinstance(syn.get(key), str) and syn[key].strip():
                desc = syn[key]
                break
        items.append(ProgrammeItem(pid, "", start, end or 0, title, subtitle,
                                   clean_text(desc, MAX_DESC, multiline=True),
                                   registry.genres_for(texts=[title, subtitle]), "bbc_rms"))
    return _finish(items, None)


def parse_orf(raw: bytes, registry: Registry) -> list[ProgrammeItem]:
    data = _json(raw)
    if not isinstance(data, list):
        raise ParseError("not an array")
    items = []
    for d in data[: MAX_ITEMS_PER_FILE * 2]:
        if not isinstance(d, dict):
            continue
        start = end = None
        if isinstance(d.get("start"), int) and not isinstance(d.get("start"), bool):
            start = d["start"] // 1000
        if isinstance(d.get("end"), int) and not isinstance(d.get("end"), bool):
            end = d["end"] // 1000
        start = start if start is not None else parse_iso_instant(d.get("startISO"))
        end = end if end is not None else parse_iso_instant(d.get("endISO"))
        bid = d.get("id")
        if start is None or not isinstance(bid, int) or isinstance(bid, bool):
            continue
        program_title = clean_text(d.get("programTitle"), MAX_TITLE)
        plain_title = clean_text(d.get("title"), MAX_TITLE)
        title = program_title or plain_title
        if not title:
            continue
        subtitle = plain_title if program_title and plain_title != program_title else ""
        ressort = d.get("ressort") if isinstance(d.get("ressort"), str) else ""
        items.append(ProgrammeItem(f"orf:{bid}", "", start, end or 0, title, subtitle,
                                   clean_text(d.get("subtitle"), MAX_DESC, multiline=True),
                                   registry.genres_for(texts=[title, subtitle], ressort=ressort[:40]),
                                   "orf_audioapi"))
    return _finish(items, None)


def parse_azuracast(raw: bytes, registry: Registry, host: str) -> list[ProgrammeItem]:
    data = _json(raw)
    if not isinstance(data, list):
        raise NoData("not a schedule")          # e.g. {"code":404,...}
    items = []
    for d in data[: MAX_ITEMS_PER_FILE * 2]:
        if not isinstance(d, dict):
            continue
        st, en, iid = d.get("start_timestamp"), d.get("end_timestamp"), d.get("id")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (st, en, iid)):
            continue
        if en <= st:
            continue                            # zero-length entries
        title = clean_text(d.get("title") or d.get("name"), MAX_TITLE)
        if not title:
            continue
        desc = d.get("description") if isinstance(d.get("description"), str) else ""
        name = d.get("name") if isinstance(d.get("name"), str) else ""
        if desc.strip() == f"Playlist: {name}".strip():
            desc = ""
        items.append(ProgrammeItem(f"azuracast:{host}:{iid}:{st}", "", st, en, title, "",
                                   clean_text(desc, MAX_DESC, multiline=True),
                                   registry.genres_for(texts=[title]), "azuracast"))
    return _finish(items, None)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _labels(categories: Any) -> list[str]:
    out: list[str] = []
    for c in categories if isinstance(categories, list) else []:
        if not isinstance(c, dict):
            continue
        parent = c.get("parent_category") if isinstance(c.get("parent_category"), dict) else {}
        out += [clean_text(c.get("label"), 60), clean_text(parent.get("label"), 60)]
    return [x for x in out[:20] if x]


def parse_abc_au_page(raw: bytes, registry: Registry, *, service_id: str, start: int, end: int
                      ) -> tuple[list[ProgrammeItem], int, int]:
    """One ABC search page: (airings of ``service_id`` starting in [start, end), total, count).

    The answer covers the whole network and every airing of each episode (days back, other state
    variants): only ``live[]`` entries whose outlet belongs to the station's service AND whose start
    lies inside the requested day are kept; one airing listed per outlet is kept once."""
    doc = _json(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ParseError("no items array")
    total, count = _int(doc.get("total")) or 0, _int(doc.get("count"))
    items: list[ProgrammeItem] = []
    seen: set[tuple[int, str]] = set()
    for d in doc["items"][: MAX_ITEMS_PER_FILE]:
        if not isinstance(d, dict):
            continue
        program = d.get("program") if isinstance(d.get("program"), dict) else {}
        program_title = clean_text(program.get("title"), MAX_TITLE)
        title = clean_text(d.get("title"), MAX_TITLE) or program_title
        arid = d.get("arid")
        if not title or not isinstance(arid, str) or not _URL_PARAM_RE.fullmatch(arid):
            continue
        subtitle = program_title if program_title and program_title != title else ""
        desc = next((x for x in (d.get("short_synopsis"), d.get("mini_synopsis"), program.get("short_synopsis"))
                     if isinstance(x, str) and x.strip()), "")
        genres = registry.genres_for(texts=_labels(d.get("categories")) + [title, subtitle])
        for live in (d.get("live") if isinstance(d.get("live"), list) else [])[:200]:
            if not isinstance(live, dict):
                continue
            outlets = live.get("outlets") if isinstance(live.get("outlets"), list) else []
            if not any(isinstance(o, dict) and isinstance(o.get("partof_service"), dict)
                       and o["partof_service"].get("service_id") == service_id for o in outlets):
                continue
            st = parse_iso_instant(live.get("start"))
            if st is None or not start <= st < end:
                continue
            en = parse_iso_instant(live.get("end"))
            secs = _int(live.get("duration_seconds"))
            if en is None and secs is not None:
                en = st + secs
            if (st, title) in seen:
                continue
            seen.add((st, title))
            stamp = _dt.datetime.fromtimestamp(st, _UTC).strftime("%Y-%m-%dT%H:%MZ")
            items.append(ProgrammeItem(f"abc:{arid}@{stamp}", "", st, en or 0, title, subtitle,
                                       clean_text(desc, MAX_DESC, multiline=True), genres, "abc_au"))
    return items, total, count if count is not None else len(doc["items"])


def parse_npr_composer(raw: bytes, registry: Registry, *, ucs: str, day: _dt.date,
                       zone: _dt.tzinfo) -> list[ProgrammeItem]:
    """An NPR Composer day file: ``date`` + ``start_time``/``end_time`` are wall clock in the
    STATION's zone (``start_utc``/``end_utc`` carry the server's zone label and are ignored); an end
    at or before the start is on the next day."""
    doc = _json(raw)
    entries = doc.get("onToday") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ParseError("no onToday array")
    items: list[ProgrammeItem] = []
    for d in entries[: MAX_ITEMS_PER_FILE * 2]:
        if not isinstance(d, dict) or d.get("date") != day.isoformat():
            continue
        oid = d.get("_id")
        hm_start, hm_end = _hm_pair(d.get("start_time")), _hm_pair(d.get("end_time"))
        program = d.get("program") if isinstance(d.get("program"), dict) else {}
        title = clean_text(program.get("name"), MAX_TITLE)
        if not title or hm_start is None or not isinstance(oid, str) or not _URL_PARAM_RE.fullmatch(oid):
            continue
        st = resolve_local(day, hm_start[0], hm_start[1], zone)
        en = 0
        if hm_end is not None:
            end_day = day + _dt.timedelta(days=1) if hm_end <= hm_start else day
            en = resolve_local(end_day, hm_end[0], hm_end[1], zone)
        raw_hosts = program.get("hosts") if isinstance(program.get("hosts"), list) else []
        hosts = [clean_text(h.get("name"), 60) for h in raw_hosts[:10] if isinstance(h, dict)]
        fmt = clean_text(program.get("program_format"), 60)
        items.append(ProgrammeItem(f"composer:{ucs}:{oid}", "", st, en, title, ", ".join(h for h in hosts if h),
                                   clean_text(program.get("program_desc"), MAX_DESC, multiline=True),
                                   registry.genres_for(texts=[fmt, title]), "npr_composer"))
    return _finish(items, None)


def _hm_pair(value: Any) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value) if isinstance(value, str) else None
    if m is None or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)), int(m.group(2))


def parse_file(source: GuideSource, raw: bytes, registry: Registry, lang: str = "",
               fdate: _dt.date | None = None) -> list[ProgrammeItem]:
    ptype = source.provider.type
    if ptype == "spi":
        return parse_spi_pi(raw, registry, provider=source.provider.base_id, zone=source.zone, lang=lang)
    if ptype == "bbc_rms":
        return parse_bbc_rms(raw, registry)
    if ptype == "orf_audioapi":
        return parse_orf(raw, registry)
    if ptype == "abc_au":
        start, end = source.day_window(fdate or _dt.date(1970, 1, 1))
        items, _total, _count = parse_abc_au_page(raw, registry, service_id=str(source.params.get("service_id")),
                                                  start=start, end=end)
        return _finish(items, None)
    if ptype == "npr_composer":
        return parse_npr_composer(raw, registry, ucs=str(source.params.get("ucs", "")),
                                  day=fdate or _dt.date(1970, 1, 1), zone=source.zone)
    return parse_azuracast(raw, registry, str(source.params.get("host", "")))


# --------------------------------------------------------------------------- service + cache


@dataclass
class DayGuide:
    """What the dialog shows for one local day."""
    state: str                         # ok | empty | none | error
    items: list[ProgrammeItem]
    source_label: str = ""
    days: int = 1                      # how many days (from today) the switcher offers
    error: str = ""


Fetcher = Callable[..., bytes]


class ProgrammeService:
    """Resolves stations to guide sources, fetches and caches provider files, assembles local days.

    Thread-safe; call the fetching methods off the GTK main loop."""

    @property
    def registry(self) -> Registry:
        return self._registry if self._registry is not None else load_registry()

    def __init__(self, registry: Registry | None = None, cache_path: Path | None = None,
                 fetcher: Fetcher | None = None, clock: Callable[[], float] = time.time,
                 zone: Callable[[], _dt.tzinfo] = local_zone, lang: str = "") -> None:
        self._registry = registry          # None: the effective registry (bundled + installed guide lists)
        self._cache_path = Path(cache_path) if cache_path is not None else None
        self._fetch = fetcher or net.fetch
        self._clock = clock
        self._zone = zone
        self.lang = lang
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._dirty = False

    # -- resolving --------------------------------------------------------------------------------
    def source_for(self, station: RadioStation) -> GuideSource | None:
        return self.registry.match(station)

    def days_for(self, source: GuideSource) -> int:
        return max(1, min(MAX_DAYS, source.provider.days_ahead + 1))

    def file_dates(self, source: GuideSource, day: _dt.date) -> list[_dt.date]:
        """The provider files that can hold programmes of the local day ``day``."""
        if source.provider.type == "azuracast":
            return [_dt.date(1970, 1, 1)]           # one schedule file, no date
        tz, fz = self._zone(), source.zone
        start = _dt.datetime(day.year, day.month, day.day, tzinfo=tz)
        end = start + _dt.timedelta(days=1)
        first = start.astimezone(fz).date()
        last = (end - _dt.timedelta(seconds=1)).astimezone(fz).date()
        if first == day:                       # the file zone's day starts with ours: the previous
            first -= _dt.timedelta(days=1)     # file may hold an item running past midnight
        today = _dt.datetime.fromtimestamp(self._clock(), fz).date()
        lo = today - _dt.timedelta(days=source.provider.days_back)
        hi = today + _dt.timedelta(days=source.provider.days_ahead)
        out = []
        d = first
        while d <= last:
            if lo <= d <= hi:
                out.append(d)
            d += _dt.timedelta(days=1)
        return out

    # -- cache ------------------------------------------------------------------------------------
    def _path(self) -> Path:
        return self._cache_path or (cache_dir() / "programme_cache.json")

    def _load(self) -> dict[str, Any]:
        if self._cache is None:
            raw = read_json_file(self._path(), max_bytes=MAX_CACHE_BYTES)
            ok = isinstance(raw, dict) and raw.get("version") == 1 and isinstance(raw.get("stations"), dict)
            self._cache = {"version": 1, "stations": dict(raw["stations"]) if ok else {}}
        return self._cache

    def save(self) -> None:
        with self._lock:
            if not self._dirty or self._cache is None:
                return
            stations = self._cache["stations"]
            order = sorted(stations, key=lambda k: stations[k].get("used", 0) if isinstance(stations[k], dict)
                           else 0)
            while len(stations) > MAX_CACHE_STATIONS:
                stations.pop(order.pop(0), None)
            data = json.dumps(self._cache, ensure_ascii=False, separators=(",", ":")).encode()
            while len(data) > MAX_CACHE_BYTES and order:
                stations.pop(order.pop(0), None)
                data = json.dumps(self._cache, ensure_ascii=False, separators=(",", ":")).encode()
            try:
                atomic_write_bytes(self._path(), data, mode=0o600)
            except OSError:
                pass
            self._dirty = False

    def _ttl(self, source: GuideSource, fdate: _dt.date, status: str) -> int:
        if status != "ok":
            return TTL_PROBE_NEGATIVE if source.probed else TTL_NEGATIVE
        if source.provider.type == "azuracast":
            return TTL_TODAY
        today = _dt.datetime.fromtimestamp(self._clock(), source.zone).date()
        return TTL_TODAY if fdate == today else TTL_OTHER_DAY

    def _cached(self, source: GuideSource, fdate: _dt.date) -> tuple[str, list] | None:
        with self._lock:
            entry = self._load()["stations"].get(source.key)
            files = entry.get("files") if isinstance(entry, dict) else None
            rec = files.get(fdate.isoformat()) if isinstance(files, dict) else None
            if not isinstance(rec, dict) or not isinstance(rec.get("t"), (int, float)):
                return None
            status = rec.get("status")
            if status not in ("ok", "none"):
                return None
            age = self._clock() - rec["t"]
            if age < 0 or age > self._ttl(source, fdate, status):
                return None
            entry["used"] = int(self._clock())
            return status, rec.get("items") if isinstance(rec.get("items"), list) else []

    def _store(self, source: GuideSource, fdate: _dt.date, status: str, items: list[ProgrammeItem]) -> None:
        with self._lock:
            stations = self._load()["stations"]
            entry = stations.get(source.key)
            if not isinstance(entry, dict) or not isinstance(entry.get("files"), dict):
                entry = {"files": {}}
                stations[source.key] = entry
            now = int(self._clock())
            entry["used"] = now
            files = entry["files"]
            for k in list(files):              # drop files older than a week
                try:
                    if _dt.date.fromisoformat(k) < fdate - _dt.timedelta(days=8):
                        files.pop(k, None)
                except ValueError:
                    files.pop(k, None)
            files[fdate.isoformat()] = {"t": now, "status": status,
                                        "items": [i.to_cache() for i in items]}
            self._dirty = True

    def cache_ok_file(self, source: GuideSource, fdate: _dt.date) -> bool:
        return self._cached(source, fdate) is not None

    def cache_ok(self, source: GuideSource, day: _dt.date) -> bool:
        """True when every file of ``day`` is cached and fresh (no request needed)."""
        return all(self._cached(source, d) is not None for d in self.file_dates(source, day))

    # -- fetching ---------------------------------------------------------------------------------
    def fetch_file(self, source: GuideSource, fdate: _dt.date, *, refresh: bool = False,
                   cancel: threading.Event | None = None) -> tuple[str, list[ProgrammeItem], str]:
        """(status, items, error) for one provider file; status ok | none | error."""
        if not refresh:
            hit = self._cached(source, fdate)
            if hit is not None:
                items = [ProgrammeItem.from_cache(r, source.provider.base_id) for r in hit[1]]
                return hit[0], [i for i in items if i is not None], ""
        if cancel is not None and cancel.is_set():
            return "error", [], "cancelled"
        url = source.url_for(fdate)
        host = source.allowed_host()
        allowed = set(source.provider.hosts) if source.provider.type != "azuracast" else {host}
        if not safe_https_url(url, allowed) or _url_host(url) != host:
            return "error", [], "host not allowed"
        def get(page_url: str) -> bytes:
            return self._fetch(page_url, headers={"User-Agent": USER_AGENT,
                                                  "Accept": "application/json, application/xml"},
                               max_bytes=MAX_RESPONSE_BYTES, timeout=FETCH_TIMEOUT, max_redirects=2,
                               allow_host=lambda h, _host=host: h == _host)

        try:
            raw = get(url)
            if source.provider.type == "abc_au":
                items = self._abc_pages(source, fdate, raw, get, allowed, host, cancel)
            else:
                items = parse_file(source, raw, self.registry, self.lang, fdate)
        except net.FetchError as err:
            if err.kind == "http_status" and err.status in (400, 404, 410):
                self._store(source, fdate, "none", [])       # status first: never parse the error body
                return "none", [], ""
            return "error", [], err.kind
        except NoData:
            self._store(source, fdate, "none", [])
            return "none", [], ""
        except ParseError as err:
            return "error", [], f"parse: {err}"
        except _Cancelled:
            return "error", [], "cancelled"
        except Exception as err:  # noqa: BLE001 — a fake/odd fetcher must not break the guide
            return "error", [], type(err).__name__
        self._store(source, fdate, "ok", items)
        return "ok", items, ""

    def _abc_pages(self, source: GuideSource, fdate: _dt.date, raw: bytes, get: Callable[[str], bytes],
                   allowed: set[str], host: str, cancel: threading.Event | None) -> list[ProgrammeItem]:
        """ABC answers in pages of 100 items: follow ``offset`` while it is below ``total``."""
        start, end = source.day_window(fdate)
        service_id = str(source.params.get("service_id"))
        items, total, count = parse_abc_au_page(raw, self.registry, service_id=service_id, start=start, end=end)
        offset, pages = count, 1
        while 0 < count and offset < total and pages < ABC_MAX_PAGES:
            if cancel is not None and cancel.is_set():
                raise _Cancelled()
            url = source.page_url(fdate, offset)
            if not safe_https_url(url, allowed) or _url_host(url) != host:
                raise ParseError("host not allowed")
            more, total, count = parse_abc_au_page(get(url), self.registry, service_id=service_id,
                                                   start=start, end=end)
            items += more
            offset += count
            pages += 1
        return _finish(items, None)

    def day_items(self, source: GuideSource, day: _dt.date, station_uuid: str = "", *,
                  refresh: bool = False, cancel: threading.Event | None = None,
                  results: dict[_dt.date, tuple[str, list[ProgrammeItem], str]] | None = None) -> DayGuide:
        tz = self._zone()
        start = int(_dt.datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        nxt = day + _dt.timedelta(days=1)
        end = int(_dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).timestamp())
        dates = self.file_dates(source, day)
        if not dates:
            return DayGuide("none", [], source.source_label, self.days_for(source))
        states, items, errors = [], {}, []
        for d in dates:
            if results is not None and d in results:
                status, got, err = results[d]
            else:
                status, got, err = self.fetch_file(source, d, refresh=refresh, cancel=cancel)
            states.append(status)
            if err:
                errors.append(err)
            for it in got:
                if it.end_utc > start and it.start_utc < end and it.id not in items:
                    items[it.id] = ProgrammeItem(it.id, station_uuid, it.start_utc, it.end_utc, it.title,
                                                 it.subtitle, it.description, it.genres, it.provider)
        self.save()
        ordered = sorted(items.values(), key=lambda i: (i.start_utc, i.id))
        if "ok" in states:
            state = "ok" if ordered else "empty"
        elif "error" in states:
            state = "error"
        else:
            state = "none"
        return DayGuide(state, ordered, source.source_label, self.days_for(source),
                        errors[0] if errors else "")

    def guide(self, station: RadioStation, day: _dt.date, *, refresh: bool = False,
              cancel: threading.Event | None = None) -> DayGuide:
        source = self.source_for(station)
        if source is None:
            return DayGuide("none", [], "", 1)
        guide = self.day_items(source, day, station.uuid, refresh=refresh, cancel=cancel)
        if source.probed and guide.state in ("none", "error"):
            return DayGuide("none", [], "", 1)              # a probe that finds nothing is "no guide"
        return guide

    def fetch_many(self, jobs: list[tuple[GuideSource, _dt.date]], *, max_files: int = MAX_FILES_PER_ASK,
                   progress: Callable[[int, int], None] | None = None,
                   cancel: threading.Event | None = None) -> dict[tuple[str, _dt.date], tuple]:
        """Fetch provider files bounded-parallel (``PER_HOST_PARALLEL`` per host), cached files first and
        free; at most ``max_files`` network requests. Returns {(source key, file date): result}."""
        results: dict[tuple[str, _dt.date], tuple] = {}
        todo: list[tuple[GuideSource, _dt.date]] = []
        seen = set()
        for src, d in jobs:
            if (src.key, d) in seen:
                continue
            seen.add((src.key, d))
            hit = self._cached(src, d)
            if hit is not None:
                items = [ProgrammeItem.from_cache(r, src.provider.base_id) for r in hit[1]]
                results[(src.key, d)] = (hit[0], [i for i in items if i is not None], "")
            else:
                todo.append((src, d))
        todo = todo[:max(0, max_files)]
        total, done = len(todo), 0
        if progress:
            progress(0, total)
        if not todo:
            return results
        sems: dict[str, threading.Semaphore] = {}
        for src, _d in todo:
            sems.setdefault(src.allowed_host(), threading.Semaphore(PER_HOST_PARALLEL))
        lock = threading.Lock()

        def one(job):
            nonlocal done
            src, d = job
            if cancel is not None and cancel.is_set():
                return job, ("error", [], "cancelled")
            with sems[src.allowed_host()]:
                res = self.fetch_file(src, d, cancel=cancel)
            with lock:
                done += 1
                if progress:
                    progress(done, total)
            return job, res

        with ThreadPoolExecutor(max_workers=min(12, total), thread_name_prefix="erm-guide") as pool:
            for (src, d), res in pool.map(one, todo):
                results[(src.key, d)] = res
        self.save()
        return results
