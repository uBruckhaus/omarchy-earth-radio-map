"""RadioStation model, strict URL validation, and geographic/continent normalization."""

from __future__ import annotations

import ipaddress
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

_NUMERIC_IP_LABEL_RE = re.compile(r"^(0x[0-9a-f]+|[0-9]+)$")

from . import net
from .categories import compute_category_mask, normalize_search_text
from .continents import continent_for_station, estimated_coords_for_country

MAX_URL_LENGTH = 2048

_COUNTRY_ALIASES: dict[str, str] = {
    "the united states of america": "United States",
    "united states of america": "United States",
    "usa": "United States",
    "the united kingdom": "United Kingdom",
    "united kingdom of great britain and northern ireland": "United Kingdom",
    "uk": "United Kingdom",
    "the russian federation": "Russia",
    "russian federation": "Russia",
    "the netherlands": "Netherlands",
    "czech republic": "Czechia",
    "republic of korea": "South Korea",
    "korea, republic of": "South Korea",
    "islamic republic of iran": "Iran",
    "bolivarian republic of venezuela": "Venezuela",
    "the philippines": "Philippines",
    "viet nam": "Vietnam",
    "the united arab emirates": "United Arab Emirates",
}


def sanitize_text(value: Any, max_len: int = 200) -> str:
    """Strip control characters and collapse whitespace from untrusted remote text."""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F else " " for ch in value)
    return " ".join(cleaned.split())[:max_len]


def _is_blocked_host(hostname: str) -> bool:
    """Local names and every non-public IP literal (same rules as radio.net: CGNAT, NAT64,
    6to4/Teredo, zone ids, odd numeric IPv4 forms ...)."""
    try:
        host = net._bare_host(hostname)
    except net.FetchError:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if labels and all(_NUMERIC_IP_LABEL_RE.match(lbl) for lbl in labels):
            return True
        return False
    return net.is_blocked_ip(ip)


def finite_float(value: Any) -> float | None:
    """A JSON/IPC number (int or float, not bool) as a finite float, else None.

    float() of a 309+ digit integer raises OverflowError and math.isfinite() of one does too,
    so every untrusted number goes through here instead of float()/isfinite() directly.
    Strings are accepted too (Radio Browser sends coordinates as text)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, str) and len(value) > 64:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdecimal() or (s[0] == "-" and s[1:].isdecimal())):
            try:
                return int(s)
            except ValueError:
                return default
    return default


def is_safe_stream_url(url: str) -> bool:
    """Strict HTTP/HTTPS URL validator rejecting flags, control chars, and local/private IPs."""
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u or len(u) > MAX_URL_LENGTH or u.startswith("-"):
        return False
    # printable ASCII only (no C0/C1 controls, spaces or look-alike characters)
    if not u.isascii() or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in u):
        return False
    try:
        parsed = urlparse(u)
        has_userinfo = parsed.username is not None or parsed.password is not None
        port = parsed.port               # ValueError for ports outside 0-65535
    except ValueError:
        return False
    if port == 0 or "\\" in u:
        return False
    if parsed.scheme.lower() not in ("http", "https") or has_userinfo:
        return False
    if not parsed.hostname or _is_blocked_host(parsed.hostname):
        return False
    return True


def clean_country(raw: str) -> str:
    text = sanitize_text(raw, 80)
    if not text:
        return ""
    return _COUNTRY_ALIASES.get(text.lower(), text)


def _valid_geo(lat: Any, lon: Any) -> tuple[float | None, float | None]:
    # a 309-digit geo_lat raises OverflowError in float(): finite_float() skips just this row
    la = finite_float(lat)
    lo = finite_float(lon)
    if la is None or lo is None:
        return (None, None)
    if la < -90.0 or la > 90.0 or lo < -180.0 or lo > 180.0:
        return (None, None)
    # Reject Null Island (0, 0) default placeholder
    if abs(la) < 0.0001 and abs(lo) < 0.0001:
        return (None, None)
    return (la, lo)


@dataclass(frozen=True)
class RadioStation:
    uuid: str
    name: str
    stream_url: str
    homepage: str = ""
    tags: tuple[str, ...] = ()
    country: str = ""
    country_code: str = ""
    state: str = ""
    language: str = ""
    codec: str = ""
    bitrate: int = 0
    votes: int = 0
    click_count: int = 0
    lat: float | None = None
    lon: float | None = None
    estimated_geo: bool = False
    category_mask: int = 0
    continent: str = "world"
    custom_name: str = ""
    group: str = ""
    is_on_demand: bool = False
    search_index: str = field(default="", repr=False)

    @property
    def display_name(self) -> str:
        return self.custom_name or self.name

    @property
    def has_geo(self) -> bool:
        return self.lat is not None and self.lon is not None

    @property
    def location_label(self) -> str:
        parts = [p for p in (self.state, self.country) if p]
        if len(parts) == 2 and parts[0].lower() == parts[1].lower():
            return parts[1]
        return ", ".join(parts)

    @property
    def quality_label(self) -> str:
        parts = []
        if self.codec:
            parts.append(self.codec)
        if self.bitrate > 0:
            parts.append(f"{self.bitrate} kbps")
        return " · ".join(parts)

    def with_custom_name(self, nickname: str) -> RadioStation:
        clean = sanitize_text(nickname, 120)
        return RadioStation.create(
            uuid=self.uuid,
            name=self.name,
            stream_url=self.stream_url,
            homepage=self.homepage,
            tags=list(self.tags),
            country=self.country,
            country_code=self.country_code,
            state=self.state,
            language=self.language,
            codec=self.codec,
            bitrate=self.bitrate,
            votes=self.votes,
            click_count=self.click_count,
            lat=self.lat,
            lon=self.lon,
            estimated_geo=self.estimated_geo,
            custom_name=clean,
            group=self.group,
            is_on_demand=self.is_on_demand,
        )

    def with_group(self, group: str) -> RadioStation:
        clean = sanitize_text(group, 48)
        return RadioStation.create(
            uuid=self.uuid,
            name=self.name,
            stream_url=self.stream_url,
            homepage=self.homepage,
            tags=list(self.tags),
            country=self.country,
            country_code=self.country_code,
            state=self.state,
            language=self.language,
            codec=self.codec,
            bitrate=self.bitrate,
            votes=self.votes,
            click_count=self.click_count,
            lat=self.lat,
            lon=self.lon,
            estimated_geo=self.estimated_geo,
            custom_name=self.custom_name,
            group=clean,
            is_on_demand=self.is_on_demand,
        )

    @classmethod
    def create(
        cls,
        *,
        uuid: str,
        name: str,
        stream_url: str,
        homepage: str = "",
        tags: list[str] | tuple[str, ...] = (),
        country: str = "",
        country_code: str = "",
        state: str = "",
        language: str = "",
        codec: str = "",
        bitrate: int = 0,
        votes: int = 0,
        click_count: int = 0,
        lat: float | None = None,
        lon: float | None = None,
        estimated_geo: bool = False,
        custom_name: str = "",
        group: str = "",
        is_on_demand: bool = False,
    ) -> RadioStation:
        clean_uuid = sanitize_text(uuid, 128)
        clean_name = sanitize_text(name, 140) or "Unknown Station"
        clean_custom = sanitize_text(custom_name, 120)
        clean_group = sanitize_text(group, 48)
        clean_cc = sanitize_text(country_code, 4).upper()
        clean_ctry = clean_country(country)
        clean_state = sanitize_text(state, 80)
        clean_lang = sanitize_text(language, 60)
        clean_codec = sanitize_text(codec, 16).upper()
        clean_tags = tuple(
            t for t in (sanitize_text(x, 40) for x in tags) if t
        )[:12]
        safe_home = homepage.strip() if is_safe_stream_url(homepage) else ""

        v_lat, v_lon = _valid_geo(lat, lon)
        est = estimated_geo
        if v_lat is None and clean_cc:
            fallback = estimated_coords_for_country(clean_cc, clean_uuid or clean_name)
            if fallback is not None:
                v_lat, v_lon = fallback
                est = True

        cont = continent_for_station(clean_cc, v_lat, v_lon)
        mask = compute_category_mask(clean_tags, name=clean_name)
        idx = normalize_search_text(
            " ".join(
                (
                    clean_name,
                    clean_custom,
                    clean_group,
                    clean_ctry,
                    clean_cc,
                    clean_state,
                    clean_lang,
                    " ".join(clean_tags),
                )
            )
        )
        return cls(
            uuid=clean_uuid,
            name=clean_name,
            stream_url=stream_url.strip(),
            homepage=safe_home,
            tags=clean_tags,
            country=clean_ctry,
            country_code=clean_cc,
            state=clean_state,
            language=clean_lang,
            codec=clean_codec,
            bitrate=max(0, int(bitrate or 0)),
            votes=max(0, int(votes or 0)),
            click_count=max(0, int(click_count or 0)),
            lat=v_lat,
            lon=v_lon,
            estimated_geo=est,
            category_mask=mask,
            continent=cont,
            custom_name=clean_custom,
            group=clean_group,
            is_on_demand=bool(is_on_demand),
            search_index=idx,
        )

    @classmethod
    def from_api_dict(cls, raw: dict[str, Any]) -> RadioStation | None:
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url_resolved") or raw.get("url") or raw.get("streamUrl") or "").strip()
        if not is_safe_stream_url(url):
            return None
        uuid = str(raw.get("stationuuid") or raw.get("uuid") or "").strip()
        if not uuid:
            return None
        raw_tags = raw.get("tags", "")
        # at most 32 raw tags are looked at (12 are kept): a huge tag list costs nothing
        if isinstance(raw_tags, str):
            tags = [t.strip() for t in raw_tags[:4096].split(",", 32)[:32] if t.strip()]
        elif isinstance(raw_tags, list):
            tags = [str(t)[:200].strip() for t in raw_tags[:32] if str(t)[:200].strip()]
        else:
            tags = []
        return cls.create(
            uuid=uuid,
            name=str(raw.get("name") or ""),
            stream_url=url,
            homepage=str(raw.get("homepage") or ""),
            tags=tags,
            country=str(raw.get("country") or ""),
            country_code=str(raw.get("countrycode") or raw.get("country_code") or raw.get("countryCode") or ""),
            state=str(raw.get("state") or ""),
            language=str(raw.get("language") or ""),
            codec=str(raw.get("codec") or ""),
            bitrate=_safe_int(raw.get("bitrate")),
            votes=_safe_int(raw.get("votes")),
            click_count=_safe_int(
                raw.get("clickcount")
                if raw.get("clickcount") is not None
                else (raw.get("click_count") if raw.get("click_count") is not None else raw.get("clickCount"))
            ),
            lat=raw.get("geo_lat", raw.get("lat")),
            lon=raw.get("geo_long", raw.get("lon")),
            estimated_geo=bool(raw.get("estimated_geo", raw.get("estimatedGeo", False))),
            custom_name=str(raw.get("custom_name") or raw.get("customName") or ""),
            group=str(raw.get("group") or ""),
            is_on_demand=bool(raw.get("is_on_demand", raw.get("isOnDemand", False))),
        )

    def to_dict(self) -> dict[str, Any]:
        out = {
            "uuid": self.uuid,
            "name": self.name,
            "url": self.stream_url,
            "homepage": self.homepage,
            "tags": list(self.tags),
            "country": self.country,
            "country_code": self.country_code,
            "state": self.state,
            "language": self.language,
            "codec": self.codec,
            "bitrate": self.bitrate,
            "votes": self.votes,
            "click_count": self.click_count,
            "lat": self.lat,
            "lon": self.lon,
            "estimated_geo": self.estimated_geo,
            "custom_name": self.custom_name,
            "group": self.group,
        }
        if self.is_on_demand:
            out["is_on_demand"] = True
        return out
