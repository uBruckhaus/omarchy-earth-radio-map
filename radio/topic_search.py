"""Modular topic search across national & international public radio archives and podcasts.

Security invariants:
- Pure Python stdlib (zero extra dependencies).
- All provider API requests and redirects are strictly HTTPS-only to public hosts.
- Every extracted audio_url, cover_url, and web_url is validated via is_safe_https_url().
- Strict response byte caps (2 MiB) and monotonic per-request deadlines.
- XML RSS parsing refuses <!DOCTYPE and <!ENTITY declarations before parsing (anti-XXE/DoS).
- Disk cache uses O_NOFOLLOW reads and atomic 0o600 writes.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import email.utils
import hashlib
import html
import http.client
import json
import math
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .categories import normalize_search_text
from .i18n import _
from .paths import atomic_write_json, cache_dir, read_json_file
from .station import RadioStation, is_safe_stream_url, sanitize_text

USER_AGENT = "EarthRadioMap/0.4.0 (Omarchy Plugin; https://github.com/uBruckhaus/omarchy-earth-radio-map)"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap per HTTP response
QUERY_CACHE_TTL_SECONDS = 10 * 60     # 10 min query cache TTL
RSS_FEED_CACHE_TTL_SECONDS = 15 * 60  # 15 min per-feed cache TTL
PROVIDER_TIMEOUT_SECONDS = 9.0
MAX_CACHED_QUERIES = 40
MAX_CACHED_FEEDS = 32

LANGUAGE_OPTIONS: tuple[str, ...] = ("", "de", "en", "fr")
BROADCASTER_OPTIONS: tuple[str, ...] = (
    "",
    "ARD",
    "Dlf",
    "BBC",
    "NPR",
    "Radio France",
    "ORF",
    "SRF",
    "CBC",
    "Podcasts",
)

_HTML_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|tr|blockquote)\b[^<>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^<>]+>")
_XML_FORBIDDEN_RE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
_ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_COUNTRY_FOR_LANG = {"de": "DE", "en": "GB", "fr": "FR"}
_MAX_DURATION_SEC = 7 * 86400  # 1 week upper bound prevents int/int64 overflow
_MAX_HTML_INPUT_CHARS = 20_000
_TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid")


def is_safe_https_url(url: str) -> bool:
    """Strict HTTPS-only URL validator rejecting private/local hosts, flags, and control chars."""
    if not is_safe_stream_url(url):
        return False
    try:
        return urllib.parse.urlparse(url.strip()).scheme.lower() == "https"
    except ValueError:
        return False


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects only over HTTPS to public non-blocked hosts."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_safe_https_url(resolved):
            return None
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_TOPIC_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler())


class ProviderFetchError(RuntimeError):
    """Typed non-fatal provider error (geo-block, timeout, HTTP error, size cap, parse error)."""

    def __init__(self, provider: str, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.provider = provider
        self.kind = kind  # geo_blocked | timeout | http_error | size_limit | parse_error | network
        self.detail = detail

    def format_user_message(self) -> str:
        if self.kind == "geo_blocked":
            return _("{0}: geo-blocked or access restricted").format(self.provider)
        if self.kind == "timeout":
            return _("{0}: timed out").format(self.provider)
        if self.kind == "size_limit":
            return _("{0}: response exceeded size limit").format(self.provider)
        return _("{0}: temporarily unavailable").format(self.provider)


def _https_fetch(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = PROVIDER_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
    allow_truncate: bool = False,
    provider_label: str = "Provider",
) -> bytes:
    """Fetch bytes over HTTPS with strict host validation, redirect check, byte cap, and deadline."""
    if not is_safe_https_url(url):
        raise ProviderFetchError(provider_label, "network", "Blocked unsafe URL")

    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    deadline = time.monotonic() + max(0.5, float(timeout))
    try:
        with _TOPIC_OPENER.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status in (403, 451):
                raise ProviderFetchError(provider_label, "geo_blocked", f"HTTP {status}")
            if status != 200:
                raise ProviderFetchError(provider_label, "http_error", f"HTTP {status}")
            chunks: list[bytes] = []
            total = 0
            read_fn = getattr(resp, "read1", None) or resp.read
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise ProviderFetchError(provider_label, "timeout", "Response read timed out")
                raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
                inner_sock = getattr(raw_sock, "_sock", None)
                if inner_sock is not None and hasattr(inner_sock, "settimeout"):
                    try:
                        inner_sock.settimeout(max(0.2, remaining))
                    except OSError:
                        pass
                to_read = min(65536, max_bytes - total + (0 if allow_truncate else 1))
                if to_read <= 0:
                    if allow_truncate:
                        break
                    raise ProviderFetchError(provider_label, "size_limit", f"Exceeded {max_bytes} bytes")
                chunk = read_fn(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    if allow_truncate:
                        overflow = total - max_bytes
                        chunks.append(chunk[:-overflow] if overflow < len(chunk) else b"")
                        break
                    raise ProviderFetchError(provider_label, "size_limit", f"Exceeded {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
    except ProviderFetchError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 451):
            raise ProviderFetchError(provider_label, "geo_blocked", f"HTTP {exc.code}") from exc
        raise ProviderFetchError(provider_label, "http_error", f"HTTP {exc.code}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ProviderFetchError(provider_label, "timeout", "Timed out") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ProviderFetchError(provider_label, "timeout", "Timed out") from exc
        raise ProviderFetchError(provider_label, "network", str(exc.reason)) from exc
    except (http.client.HTTPException, OSError) as exc:
        raise ProviderFetchError(provider_label, "network", str(exc)) from exc


def strip_html(raw: Any, max_len: int = 360) -> str:
    """Strip HTML tags, unescape entities, and sanitize remote summary text (linear time)."""
    if not isinstance(raw, str) or not raw:
        return ""
    bounded = raw[:_MAX_HTML_INPUT_CHARS]
    spaced = _HTML_BLOCK_TAG_RE.sub(" ", bounded)
    no_tags = _HTML_TAG_RE.sub("", spaced)
    unescaped = html.unescape(no_tags)
    return sanitize_text(unescaped, max_len)


def parse_date_to_iso(raw: Any) -> str:
    """Normalize ISO-8601 or RFC-2822 timestamps into an ISO-8601 UTC string."""
    if not isinstance(raw, str):
        return ""
    text = sanitize_text(raw, 64)
    if not text:
        return ""
    # Try ISO-8601 first
    iso_cand = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        pass
    # Try RFC-2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return ""


def iso_sort_timestamp(iso_str: str) -> float:
    """Convert normalized ISO-8601 string into epoch seconds for sorting (0.0 if unknown)."""
    if not iso_str:
        return 0.0
    cand = iso_str[:-1] + "+00:00" if iso_str.endswith(("Z", "z")) else iso_str
    try:
        dt = datetime.datetime.fromisoformat(cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def parse_duration_seconds(raw: Any) -> int:
    """Parse integer seconds, float seconds, or HH:MM:SS / MM:SS strings into clamped integer seconds."""
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and not math.isfinite(raw):
            return 0
        try:
            return max(0, min(_MAX_DURATION_SEC, int(round(raw))))
        except (OverflowError, ValueError):
            return 0
    if not isinstance(raw, str):
        return 0
    text = raw.strip()
    if not text or len(text) > 32:
        return 0
    if text.isdecimal():
        try:
            return max(0, min(_MAX_DURATION_SEC, int(text)))
        except ValueError:
            return 0
    parts = text.split(":")
    if len(parts) in (2, 3) and all(p.strip().isdecimal() and len(p.strip()) <= 8 for p in parts):
        nums = [int(p.strip()) for p in parts]
        if len(nums) == 2:
            total = nums[0] * 60 + nums[1]
        else:
            total = nums[0] * 3600 + nums[1] * 60 + nums[2]
        return max(0, min(_MAX_DURATION_SEC, total))
    try:
        val = float(text)
        if not math.isfinite(val):
            return 0
        return max(0, min(_MAX_DURATION_SEC, int(round(val))))
    except (ValueError, OverflowError):
        return 0


def format_duration(seconds: int | float) -> str:
    """Format duration seconds as mm:ss or h:mm:ss."""
    total = max(0, int(round(float(seconds or 0))))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_short_date(iso_str: str) -> str:
    """Return YYYY-MM-DD from an ISO-8601 date string."""
    if not iso_str or len(iso_str) < 10:
        return ""
    return iso_str[:10]


def canonical_broadcaster(broadcaster: str, provider_id: str = "") -> str:
    """Map display broadcaster label to a canonical filter chip id."""
    low = (broadcaster or "").strip().lower()
    if not low:
        return "Podcasts" if provider_id == "itunes_podcasts" else ""
    if "deutschlandfunk" in low or low == "dlf" or low.startswith("dlf "):
        return "Dlf"
    if low == "ard" or low.startswith("ard "):
        return "ARD"
    if low == "bbc" or low.startswith("bbc "):
        return "BBC"
    if low == "npr" or low.startswith("npr "):
        return "NPR"
    if "radio france" in low or "france inter" in low or "france culture" in low or "franceinfo" in low:
        return "Radio France"
    if low == "orf" or low.startswith("orf ") or "ö1" in low or "oe1" in low:
        return "ORF"
    if low == "srf" or low.startswith("srf "):
        return "SRF"
    if low == "cbc" or low.startswith("cbc "):
        return "CBC"
    if low == "podcasts" or provider_id == "itunes_podcasts":
        return "Podcasts"
    return broadcaster.strip()


def broadcaster_badge_code(broadcaster: str) -> str:
    """Short 2-4 char badge text for the Now Playing monogram."""
    canon = canonical_broadcaster(broadcaster)
    mapping = {
        "ARD": "ARD",
        "Dlf": "Dlf",
        "BBC": "BBC",
        "NPR": "NPR",
        "Radio France": "RF",
        "ORF": "ORF",
        "SRF": "SRF",
        "CBC": "CBC",
        "Podcasts": "POD",
    }
    return mapping.get(canon, "OD")


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "|".join(p.strip() for p in parts if p)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _clean_audio_url_for_dedup(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url.strip())
        q_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=False)
            if not k.lower().startswith(_TRACKING_QUERY_PREFIXES)
        ]
        q_pairs.sort()
        qs = f"?{urllib.parse.urlencode(q_pairs)}" if q_pairs else ""
        return f"{p.scheme.lower()}://{(p.hostname or '').lower()}{p.path.rstrip('/')}{qs}"
    except ValueError:
        return url.strip().lower()


@dataclass(frozen=True)
class AudioContribution:
    id: str
    title: str
    broadcaster: str
    show_title: str = ""
    summary: str = ""
    published_at: str = ""
    duration_sec: int = 0
    language: str = ""
    audio_url: str = ""
    cover_url: str = ""
    web_url: str = ""
    provider_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "broadcaster": self.broadcaster,
            "show_title": self.show_title,
            "summary": self.summary,
            "published_at": self.published_at,
            "duration_sec": self.duration_sec,
            "language": self.language,
            "audio_url": self.audio_url,
            "cover_url": self.cover_url,
            "web_url": self.web_url,
            "provider_id": self.provider_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AudioContribution | None:
        if not isinstance(raw, dict):
            return None
        audio_url = str(raw.get("audio_url") or "").strip()
        if not is_safe_https_url(audio_url):
            return None
        title = sanitize_text(raw.get("title") or "", 180)
        if not title:
            return None
        broadcaster = sanitize_text(raw.get("broadcaster") or "", 64) or "Podcasts"
        cid = sanitize_text(raw.get("id") or "", 120) or _stable_id("item", audio_url, title)
        cover_raw = str(raw.get("cover_url") or "").strip()
        web_raw = str(raw.get("web_url") or "").strip()
        return cls(
            id=cid,
            title=title,
            broadcaster=broadcaster,
            show_title=sanitize_text(raw.get("show_title") or "", 120),
            summary=sanitize_text(raw.get("summary") or "", 360),
            published_at=parse_date_to_iso(raw.get("published_at") or ""),
            duration_sec=parse_duration_seconds(raw.get("duration_sec")),
            language=sanitize_text(raw.get("language") or "", 12).lower(),
            audio_url=audio_url,
            cover_url=cover_raw if is_safe_https_url(cover_raw) else "",
            web_url=web_raw if is_safe_https_url(web_raw) else "",
            provider_id=sanitize_text(raw.get("provider_id") or "", 40),
        )

    def to_station(self) -> RadioStation:
        """Create an on-demand RadioStation wrapper for MpvPlayer & MprisService."""
        uuid = self.id if self.id.startswith("topic-") else f"topic-{self.id}"
        tags = [t for t in (self.broadcaster, self.show_title, "on-demand") if t]
        return RadioStation.create(
            uuid=uuid,
            name=self.title,
            stream_url=self.audio_url,
            homepage=self.web_url,
            tags=tags,
            country=self.broadcaster,
            country_code="",
            state=self.show_title,
            language=self.language,
            is_on_demand=True,
        )


@dataclass
class TopicSearchQuery:
    query: str
    language: str = ""
    broadcaster: str = ""
    sort_mode: str = "relevance"  # relevance | newest
    limit: int = 30

    def normalized(self) -> TopicSearchQuery:
        lang = (self.language or "").strip().lower()
        if lang not in ("", "de", "en", "fr"):
            lang = ""
        bc = (self.broadcaster or "").strip()
        if bc not in BROADCASTER_OPTIONS:
            bc = ""
        sort_m = "newest" if self.sort_mode == "newest" else "relevance"
        lim = max(1, min(60, int(self.limit or 30)))
        return TopicSearchQuery(
            query=sanitize_text(self.query, 160),
            language=lang,
            broadcaster=bc,
            sort_mode=sort_m,
            limit=lim,
        )

    def cache_key(self) -> str:
        n = self.normalized()
        return f"{normalize_search_text(n.query)}|{n.language}|{n.broadcaster}|{n.sort_mode}|{n.limit}"


@dataclass
class TopicSearchResult:
    items: list[AudioContribution] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    from_cache: bool = False


class TopicSearchProvider(ABC):
    provider_id: str = ""
    label: str = ""
    supported_languages: frozenset[str] = frozenset()
    supported_broadcasters: frozenset[str] = frozenset()

    def matches(self, query: TopicSearchQuery) -> bool:
        if query.language and self.supported_languages and query.language not in self.supported_languages:
            return False
        if query.broadcaster and self.supported_broadcasters and query.broadcaster not in self.supported_broadcasters:
            return False
        return True

    @abstractmethod
    def search(self, query: TopicSearchQuery) -> list[AudioContribution]:
        raise NotImplementedError


# --- Provider 1: ARD Audiothek GraphQL ---

_ARD_GRAPHQL_URL = "https://api.ardaudiothek.de/graphql"
_ARD_GRAPHQL_QUERY = """query TopicSearch($q: String!, $limit: Int!) {
  search(query: $q, limit: $limit) {
    items {
      nodes {
        id
        title
        summary
        duration
        publishDate
        sharingUrl
        image {
          url1X1
        }
        programSet {
          title
          publicationService {
            title
          }
        }
        audios {
          url
          downloadUrl
          mimeType
        }
      }
    }
  }
}"""


def _classify_ard_broadcaster(pub_service_title: str) -> str:
    clean = sanitize_text(pub_service_title, 64)
    low = clean.lower()
    if "deutschlandfunk nova" in low or "dlf nova" in low:
        return "Dlf Nova"
    if "deutschlandfunk kultur" in low or "dlf kultur" in low:
        return "Dlf Kultur"
    if "deutschlandfunk" in low or low == "dlf" or low.startswith("dlf "):
        return "Dlf"
    if clean:
        return clean if low.startswith("ard") else f"ARD · {clean}"
    return "ARD"


def _pick_ard_audio_url(audios: Any) -> str:
    if not isinstance(audios, list):
        return ""
    preferred: list[str] = []
    fallback: list[str] = []
    for entry in audios:
        if not isinstance(entry, dict):
            continue
        mime = str(entry.get("mimeType") or "").lower()
        for key in ("url", "downloadUrl"):
            cand = str(entry.get(key) or "").strip()
            if not is_safe_https_url(cand):
                continue
            if any(m in mime for m in ("mpeg", "mp3", "aac", "mp4", "ogg", "opus")):
                preferred.append(cand)
            else:
                fallback.append(cand)
    return preferred[0] if preferred else (fallback[0] if fallback else "")


class ArdAudiothekProvider(TopicSearchProvider):
    provider_id = "ard_audiothek"
    label = "ARD Audiothek"
    supported_languages = frozenset({"de"})
    supported_broadcasters = frozenset({"ARD", "Dlf"})

    def __init__(self, *, timeout: float = PROVIDER_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout

    def parse_response(
        self, payload: dict[str, Any], *, broadcaster_filter: str = ""
    ) -> list[AudioContribution]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data")
        if not isinstance(data, dict):
            return []
        search_obj = data.get("search")
        if not isinstance(search_obj, dict):
            return []
        items_obj = search_obj.get("items")
        if isinstance(items_obj, dict):
            nodes = items_obj.get("nodes")
        elif isinstance(items_obj, list):
            nodes = items_obj
        else:
            nodes = search_obj.get("nodes")
        if not isinstance(nodes, list):
            return []

        results: list[AudioContribution] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            audio_url = _pick_ard_audio_url(node.get("audios"))
            if not audio_url:
                continue
            title = sanitize_text(node.get("title") or "", 180)
            if not title:
                continue
            prog = node.get("programSet") if isinstance(node.get("programSet"), dict) else {}
            show_title = sanitize_text(prog.get("title") or "", 120)
            pub_svc = prog.get("publicationService") if isinstance(prog.get("publicationService"), dict) else {}
            broadcaster = _classify_ard_broadcaster(str(pub_svc.get("title") or ""))
            if broadcaster_filter and canonical_broadcaster(broadcaster, self.provider_id) != broadcaster_filter:
                continue

            raw_id = sanitize_text(str(node.get("id") or ""), 80)
            cid = f"ard-{raw_id}" if raw_id else _stable_id("ard", audio_url, title)
            img_obj = node.get("image") if isinstance(node.get("image"), dict) else {}
            raw_cover = str(img_obj.get("url1X1") or "").strip().replace("{width}", "256")
            cover_url = raw_cover if is_safe_https_url(raw_cover) else ""
            raw_web = str(node.get("sharingUrl") or "").strip()
            web_url = raw_web if is_safe_https_url(raw_web) else ""

            results.append(
                AudioContribution(
                    id=cid,
                    title=title,
                    broadcaster=broadcaster,
                    show_title=show_title,
                    summary=strip_html(node.get("summary") or "", 360),
                    published_at=parse_date_to_iso(node.get("publishDate") or ""),
                    duration_sec=parse_duration_seconds(node.get("duration")),
                    language="de",
                    audio_url=audio_url,
                    cover_url=cover_url,
                    web_url=web_url,
                    provider_id=self.provider_id,
                )
            )
        return results

    def search(self, query: TopicSearchQuery) -> list[AudioContribution]:
        q = query.normalized()
        if not q.query:
            return []
        fetch_limit = min(40, max(15, q.limit * 2 if q.broadcaster else q.limit))
        body = json.dumps(
            {"query": _ARD_GRAPHQL_QUERY, "variables": {"q": q.query, "limit": fetch_limit}},
            ensure_ascii=False,
        ).encode("utf-8")
        raw = _https_fetch(
            _ARD_GRAPHQL_URL,
            method="POST",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=self._timeout,
            max_bytes=MAX_RESPONSE_BYTES,
            provider_label=self.label,
        )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProviderFetchError(self.label, "parse_error", str(exc)) from exc
        if not isinstance(payload, dict):
            raise ProviderFetchError(self.label, "parse_error", "Invalid GraphQL response")
        if payload.get("errors") and not payload.get("data"):
            raise ProviderFetchError(self.label, "parse_error", "GraphQL returned errors")
        return self.parse_response(payload, broadcaster_filter=q.broadcaster)


# --- Provider 2: Curated Public Radio RSS Feeds ---

@dataclass(frozen=True)
class RssFeedSpec:
    url: str
    broadcaster: str
    canonical_broadcaster: str
    show_title: str
    language: str


CURATED_RSS_FEEDS: tuple[RssFeedSpec, ...] = (
    # Dlf
    RssFeedSpec("https://www.deutschlandfunk.de/podcast-104.xml", "Dlf", "Dlf", "Der Tag", "de"),
    RssFeedSpec("https://www.deutschlandfunk.de/informationen-am-morgen-102.xml", "Dlf", "Dlf", "Deutschlandfunk aktuell", "de"),
    RssFeedSpec("https://www.deutschlandfunk.de/forschung-aktuell-104.xml", "Dlf", "Dlf", "Forschung aktuell", "de"),
    RssFeedSpec("https://www.deutschlandfunk.de/hintergrund-102.xml", "Dlf", "Dlf", "Hintergrund Politik", "de"),
    # Dlf Kultur
    RssFeedSpec("https://www.deutschlandfunkkultur.de/studio-9-der-tag-mit-102.xml", "Dlf Kultur", "Dlf", "Studio 9", "de"),
    RssFeedSpec("https://www.deutschlandfunkkultur.de/podcast-fazit-kultur-vom-tage-100.xml", "Dlf Kultur", "Dlf", "Fazit", "de"),
    # Dlf Nova
    RssFeedSpec("https://www.deutschlandfunknova.de/podcast/hoersaal-der-podcast", "Dlf Nova", "Dlf", "Hörsaal", "de"),
    # ORF
    RssFeedSpec("https://podcast.orf.at/podcast/oe1/oe1_journale/oe1_journale.xml", "ORF Ö1", "ORF", "Ö1 Journale", "de"),
    RssFeedSpec("https://podcast.orf.at/podcast/oe1/oe1_gehoertvertieft/oe1_gehoertvertieft.xml", "ORF Ö1", "ORF", "Ö1 gehört vertieft", "de"),
    # SRF
    RssFeedSpec("https://www.srf.ch/feed/podcast/sd/28549e81-c453-4671-92ad-cb28796d06a8.xml", "SRF", "SRF", "Echo der Zeit", "de"),
    # BBC
    RssFeedSpec("https://podcasts.files.bbci.co.uk/p02nq0gn.rss", "BBC", "BBC", "Global News", "en"),
    RssFeedSpec("https://podcasts.files.bbci.co.uk/p02nq0lx.rss", "BBC", "BBC", "World Service Documentaries", "en"),
    # NPR
    RssFeedSpec("https://feeds.npr.org/510318/podcast.xml", "NPR", "NPR", "Up First", "en"),
    RssFeedSpec("https://feeds.npr.org/510355/podcast.xml", "NPR", "NPR", "Consider This", "en"),
    # Radio France
    RssFeedSpec("https://radiofrance-podcast.net/podcast09/rss_10241.xml", "Radio France", "Radio France", "France Inter Le 7/10", "fr"),
    # CBC
    RssFeedSpec("https://www.cbc.ca/podcasting/includes/hourlynews.xml", "CBC", "CBC", "CBC World Report", "en"),
)


def parse_safe_xml(raw_bytes: bytes, *, max_bytes: int = MAX_RESPONSE_BYTES) -> ET.Element:
    """Safely parse RSS XML bytes, rejecting DOCTYPE/ENTITY in any encoding (incl. UTF-16) and oversize payloads."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError("Expected XML bytes")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"XML payload exceeds {max_bytes} bytes")
    if _XML_FORBIDDEN_RE.search(raw_bytes):
        raise ValueError("Rejected XML containing DOCTYPE or ENTITY declaration")

    def _forbid(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("Rejected XML containing DOCTYPE or ENTITY declaration")

    # Validate through stdlib expat first so UTF-16 / UTF-32 / BOM DOCTYPE/ENTITY declarations
    # are deterministically blocked before ElementTree builds the DOM.
    validator = expat.ParserCreate()
    validator.StartDoctypeDeclHandler = _forbid
    validator.EntityDeclHandler = _forbid
    validator.UnparsedEntityDeclHandler = _forbid
    validator.NotationDeclHandler = _forbid
    try:
        validator.Parse(raw_bytes, True)
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc
    return ET.fromstring(raw_bytes)


def _close_truncated_rss(raw_bytes: bytes) -> bytes:
    """If an RSS payload was capped at MAX_RESPONSE_BYTES mid-stream, trim to last complete </item>."""
    if b"</rss>" in raw_bytes[-256:].lower():
        return raw_bytes
    idx = raw_bytes.rfind(b"</item>")
    if idx == -1:
        idx = raw_bytes.rfind(b"</ITEM>")
    if idx == -1:
        return raw_bytes
    return raw_bytes[: idx + len(b"</item>")] + b"</channel></rss>"


def _child_text(elem: ET.Element, *tags: str) -> str:
    for tag in tags:
        found = elem.find(tag)
        if found is not None and found.text and found.text.strip():
            return found.text.strip()
    return ""


def parse_rss_feed(raw_bytes: bytes, feed: RssFeedSpec, *, provider_id: str = "public_radio_rss") -> list[AudioContribution]:
    """Parse an RSS 2.0 podcast feed into validated AudioContribution items."""
    root = parse_safe_xml(raw_bytes)
    channel = root.find("channel") if root.tag != "channel" else root
    if channel is None:
        return []

    channel_title = sanitize_text(_child_text(channel, "title"), 120) or feed.show_title
    channel_cover = ""
    ch_it_img = channel.find(f"{{{_ITUNES_NS}}}image")
    if ch_it_img is not None:
        href = (ch_it_img.attrib.get("href") or "").strip()
        if is_safe_https_url(href):
            channel_cover = href
    if not channel_cover:
        ch_img_url = _child_text(channel, "image/url")
        if is_safe_https_url(ch_img_url):
            channel_cover = ch_img_url

    items: list[AudioContribution] = []
    for node in channel.findall("item"):
        enclosure = node.find("enclosure")
        audio_url = (enclosure.attrib.get("url") or "").strip() if enclosure is not None else ""
        if not is_safe_https_url(audio_url):
            continue
        title = sanitize_text(_child_text(node, "title"), 180)
        if not title:
            continue
        summary_raw = _child_text(node, f"{{{_ITUNES_NS}}}summary", "description", f"{{{_ITUNES_NS}}}subtitle")
        summary = strip_html(summary_raw, 360)
        pub_iso = parse_date_to_iso(_child_text(node, "pubDate"))
        dur_sec = parse_duration_seconds(_child_text(node, f"{{{_ITUNES_NS}}}duration"))
        link_raw = _child_text(node, "link")
        web_url = link_raw if is_safe_https_url(link_raw) else ""

        cover_url = channel_cover
        item_img = node.find(f"{{{_ITUNES_NS}}}image")
        if item_img is not None:
            ihref = (item_img.attrib.get("href") or "").strip()
            if is_safe_https_url(ihref):
                cover_url = ihref

        guid = _child_text(node, "guid")
        cid = _stable_id("rss", feed.canonical_broadcaster, guid or audio_url, title)
        items.append(
            AudioContribution(
                id=cid,
                title=title,
                broadcaster=feed.broadcaster,
                show_title=feed.show_title or channel_title,
                summary=summary,
                published_at=pub_iso,
                duration_sec=dur_sec,
                language=feed.language,
                audio_url=audio_url,
                cover_url=cover_url,
                web_url=web_url,
                provider_id=provider_id,
            )
        )
        if len(items) >= 120:
            break
    return items


def score_contribution_relevance(item: AudioContribution, query_text: str) -> float:
    """Compute keyword relevance score across title, show_title, broadcaster, and summary."""
    q_norm = normalize_search_text(query_text)
    tokens = [t for t in q_norm.split() if t]
    if not tokens:
        return 0.0
    title_norm = normalize_search_text(item.title)
    show_norm = normalize_search_text(item.show_title)
    summary_norm = normalize_search_text(item.summary)
    bc_norm = normalize_search_text(item.broadcaster)
    combined = f"{title_norm} {show_norm} {bc_norm} {summary_norm}"

    # Require every token to appear somewhere for multi-word precision
    if not all(tok in combined for tok in tokens):
        return 0.0

    score = 0.0
    if q_norm in title_norm:
        score += 18.0
    elif q_norm in show_norm:
        score += 9.0
    elif q_norm in summary_norm:
        score += 5.0

    for tok in tokens:
        if tok in title_norm:
            score += 6.0
        if tok in show_norm:
            score += 3.0
        if tok in bc_norm:
            score += 2.0
        if tok in summary_norm:
            score += 1.5

    # Small recency bonus (up to +2.0 for items within last 30 days)
    ts = iso_sort_timestamp(item.published_at)
    if ts > 0:
        age_days = max(0.0, (time.time() - ts) / 86400.0)
        score += max(0.0, 2.0 - min(2.0, age_days / 15.0))
    return score


class PublicRadioRssProvider(TopicSearchProvider):
    provider_id = "public_radio_rss"
    label = "Public Radio RSS"
    supported_languages = frozenset({"de", "en", "fr"})
    supported_broadcasters = frozenset({"Dlf", "ORF", "SRF", "BBC", "NPR", "Radio France", "CBC"})

    def __init__(
        self,
        *,
        feeds: tuple[RssFeedSpec, ...] = CURATED_RSS_FEEDS,
        timeout: float = PROVIDER_TIMEOUT_SECONDS,
        feed_ttl: float = RSS_FEED_CACHE_TTL_SECONDS,
    ) -> None:
        self._feeds = feeds
        self._timeout = timeout
        self._feed_ttl = float(feed_ttl)
        self._lock = threading.Lock()
        self._feed_cache: dict[str, tuple[float, list[AudioContribution]]] = {}

    def select_feeds(self, query: TopicSearchQuery) -> list[RssFeedSpec]:
        q = query.normalized()
        selected: list[RssFeedSpec] = []
        for f in self._feeds:
            if q.language and f.language != q.language:
                continue
            if q.broadcaster and f.canonical_broadcaster != q.broadcaster:
                continue
            selected.append(f)
        return selected

    def load_persisted_feed_cache(self, raw_feeds: dict[str, Any]) -> None:
        if not isinstance(raw_feeds, dict):
            return
        now = time.time()
        with self._lock:
            for url, entry in raw_feeds.items():
                if not isinstance(entry, dict):
                    continue
                saved_at = entry.get("saved_at", 0)
                if not isinstance(saved_at, (int, float)) or (now - float(saved_at)) >= self._feed_ttl:
                    continue
                raw_items = entry.get("items")
                if not isinstance(raw_items, list):
                    continue
                parsed = [c for c in (AudioContribution.from_dict(x) for x in raw_items) if c is not None]
                if parsed:
                    self._feed_cache[str(url)] = (float(saved_at), parsed)

    def export_feed_cache(self) -> dict[str, Any]:
        now = time.time()
        out: dict[str, Any] = {}
        with self._lock:
            valid = [
                (url, saved_at, items)
                for url, (saved_at, items) in self._feed_cache.items()
                if (now - saved_at) < self._feed_ttl
            ]
        valid.sort(key=lambda x: x[1], reverse=True)
        for url, saved_at, items in valid[:MAX_CACHED_FEEDS]:
            out[url] = {
                "saved_at": int(saved_at),
                "items": [c.to_dict() for c in items],
            }
        return out

    def _fetch_single_feed(self, feed: RssFeedSpec) -> list[AudioContribution]:
        now = time.time()
        with self._lock:
            cached = self._feed_cache.get(feed.url)
            if cached is not None and (now - cached[0]) < self._feed_ttl:
                return list(cached[1])
        raw = _https_fetch(
            feed.url,
            headers={"Accept": "application/rss+xml, application/xml, text/xml;q=0.9"},
            timeout=self._timeout,
            max_bytes=MAX_RESPONSE_BYTES,
            allow_truncate=True,
            provider_label=f"{feed.broadcaster} ({feed.show_title})",
        )
        if len(raw) >= MAX_RESPONSE_BYTES - 32:
            raw = _close_truncated_rss(raw)
        try:
            items = parse_rss_feed(raw, feed, provider_id=self.provider_id)
        except (ET.ParseError, ValueError) as exc:
            raise ProviderFetchError(
                f"{feed.broadcaster} ({feed.show_title})", "parse_error", str(exc)
            ) from exc
        with self._lock:
            self._feed_cache[feed.url] = (time.time(), items)
        return list(items)

    def search_with_errors(self, query: TopicSearchQuery) -> tuple[list[AudioContribution], list[str]]:
        q = query.normalized()
        if not q.query:
            return ([], [])
        feeds = self.select_feeds(q)
        if not feeds:
            return ([], [])

        matched: list[tuple[float, AudioContribution]] = []
        errors: list[str] = []

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(feeds)), thread_name_prefix="topic-rss")
        fut_to_feed = {pool.submit(self._fetch_single_feed, feed): feed for feed in feeds}
        try:
            done, not_done = concurrent.futures.wait(fut_to_feed.keys(), timeout=self._timeout + 1.0)
            for fut in done:
                feed = fut_to_feed[fut]
                try:
                    feed_items = fut.result()
                except ProviderFetchError as exc:
                    errors.append(exc.format_user_message())
                    continue
                except Exception:
                    errors.append(_("{0}: temporarily unavailable").format(feed.broadcaster))
                    continue
                for item in feed_items:
                    sc = score_contribution_relevance(item, q.query)
                    if sc > 0.0:
                        matched.append((sc, item))
            for fut in not_done:
                feed = fut_to_feed[fut]
                fut.cancel()
                errors.append(_("{0}: timed out").format(feed.broadcaster))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        matched.sort(key=lambda pair: (-pair[0], -iso_sort_timestamp(pair[1].published_at)))
        # Deduplicate errors while preserving order
        uniq_errors = list(dict.fromkeys(errors))
        return ([item for _sc, item in matched[: q.limit]], uniq_errors)

    def search(self, query: TopicSearchQuery) -> list[AudioContribution]:
        items, _errors = self.search_with_errors(query)
        return items


# --- Provider 3: iTunes Podcast Search API ---

_ITUNES_SEARCH_URL = "https://itunes.apple.com/search"


class ItunesPodcastProvider(TopicSearchProvider):
    provider_id = "itunes_podcasts"
    label = "Podcasts"
    supported_languages = frozenset({"de", "en", "fr"})
    supported_broadcasters = frozenset({"Podcasts"})

    def __init__(self, *, timeout: float = PROVIDER_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout

    def parse_response(self, payload: dict[str, Any], *, language: str = "") -> list[AudioContribution]:
        if not isinstance(payload, dict):
            return []
        rows = payload.get("results")
        if not isinstance(rows, list):
            return []
        out: list[AudioContribution] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            audio_url = str(row.get("episodeUrl") or "").strip()
            if not is_safe_https_url(audio_url):
                continue
            title = sanitize_text(row.get("trackName") or "", 180)
            if not title:
                continue
            show = sanitize_text(row.get("collectionName") or "", 120)
            desc = row.get("shortDescription") or row.get("description") or ""
            summary = strip_html(desc, 360)
            pub_iso = parse_date_to_iso(row.get("releaseDate") or "")
            raw_ms = row.get("trackTimeMillis")
            if (
                isinstance(raw_ms, (int, float))
                and not isinstance(raw_ms, bool)
                and math.isfinite(float(raw_ms))
                and raw_ms > 0
            ):
                dur_sec = max(0, min(_MAX_DURATION_SEC, int(round(float(raw_ms) / 1000.0))))
            else:
                dur_sec = 0
            raw_cover = str(row.get("artworkUrl160") or row.get("artworkUrl600") or "").strip()
            cover_url = raw_cover if is_safe_https_url(raw_cover) else ""
            raw_web = str(row.get("trackViewUrl") or row.get("collectionViewUrl") or "").strip()
            web_url = raw_web if is_safe_https_url(raw_web) else ""
            raw_id = sanitize_text(str(row.get("trackId") or ""), 80)
            cid = f"itunes-{raw_id}" if raw_id else _stable_id("itunes", audio_url, title)
            out.append(
                AudioContribution(
                    id=cid,
                    title=title,
                    broadcaster="Podcasts",
                    show_title=show,
                    summary=summary,
                    published_at=pub_iso,
                    duration_sec=dur_sec,
                    language=language or "",
                    audio_url=audio_url,
                    cover_url=cover_url,
                    web_url=web_url,
                    provider_id=self.provider_id,
                )
            )
        return out

    def search(self, query: TopicSearchQuery) -> list[AudioContribution]:
        q = query.normalized()
        if not q.query:
            return []
        country = _COUNTRY_FOR_LANG.get(q.language, "US")
        params = {
            "term": q.query,
            "media": "podcast",
            "entity": "podcastEpisode",
            "limit": str(min(30, max(10, q.limit))),
            "country": country,
        }
        url = f"{_ITUNES_SEARCH_URL}?{urllib.parse.urlencode(params)}"
        raw = _https_fetch(
            url,
            headers={"Accept": "application/json"},
            timeout=self._timeout,
            max_bytes=MAX_RESPONSE_BYTES,
            provider_label=self.label,
        )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProviderFetchError(self.label, "parse_error", str(exc)) from exc
        return self.parse_response(payload, language=q.language)


# --- Aggregator ---

class TopicSearchAggregator:
    """Runs matching TopicSearchProviders concurrently with caching, dedup, filtering, and sorting."""

    def __init__(
        self,
        *,
        providers: list[TopicSearchProvider] | None = None,
        cache_path: Path | None = None,
        query_ttl: float = QUERY_CACHE_TTL_SECONDS,
        provider_timeout: float = PROVIDER_TIMEOUT_SECONDS,
    ) -> None:
        self._providers: list[TopicSearchProvider] = (
            list(providers)
            if providers is not None
            else [
                ArdAudiothekProvider(timeout=provider_timeout),
                PublicRadioRssProvider(timeout=provider_timeout),
                ItunesPodcastProvider(timeout=provider_timeout),
            ]
        )
        self._cache_path = cache_path or (cache_dir() / "topic_cache.json")
        self._query_ttl = float(query_ttl)
        self._provider_timeout = float(provider_timeout)
        self._lock = threading.Lock()
        self._disk_lock = threading.Lock()
        self._query_cache: dict[str, tuple[float, list[AudioContribution], list[str]]] = {}
        self._load_disk_cache()

    @property
    def providers(self) -> list[TopicSearchProvider]:
        return list(self._providers)

    def _load_disk_cache(self) -> None:
        raw = read_json_file(self._cache_path)
        if not isinstance(raw, dict):
            return
        now = time.time()
        raw_queries = raw.get("queries")
        if isinstance(raw_queries, dict):
            with self._lock:
                for key, entry in raw_queries.items():
                    if not isinstance(entry, dict):
                        continue
                    saved_at = entry.get("saved_at", 0)
                    if not isinstance(saved_at, (int, float)) or (now - float(saved_at)) >= self._query_ttl:
                        continue
                    raw_items = entry.get("items")
                    if not isinstance(raw_items, list):
                        continue
                    items = [c for c in (AudioContribution.from_dict(x) for x in raw_items) if c is not None]
                    errs = [sanitize_text(e, 180) for e in (entry.get("errors") or []) if isinstance(e, str)]
                    self._query_cache[str(key)] = (float(saved_at), items, errs)
        raw_feeds = raw.get("rss_feeds")
        if isinstance(raw_feeds, dict):
            for prov in self._providers:
                if isinstance(prov, PublicRadioRssProvider):
                    prov.load_persisted_feed_cache(raw_feeds)

    def _save_disk_cache(self) -> None:
        with self._disk_lock:
            now = time.time()
            with self._lock:
                valid = [
                    (k, ts, items, errs)
                    for k, (ts, items, errs) in self._query_cache.items()
                    if (now - ts) < self._query_ttl
                ]
                valid.sort(key=lambda x: x[1], reverse=True)
                valid = valid[:MAX_CACHED_QUERIES]
                self._query_cache = {k: (ts, items, errs) for k, ts, items, errs in valid}
            queries_out: dict[str, Any] = {}
            for k, ts, items, errs in valid:
                queries_out[k] = {
                    "saved_at": int(ts),
                    "items": [c.to_dict() for c in items],
                    "errors": list(errs),
                }
            rss_feeds_out: dict[str, Any] = {}
            for prov in self._providers:
                if isinstance(prov, PublicRadioRssProvider):
                    rss_feeds_out.update(prov.export_feed_cache())

            payload = {"queries": queries_out, "rss_feeds": rss_feeds_out}
            try:
                atomic_write_json(self._cache_path, payload, mode=0o600)
            except OSError:
                pass

    def clear_cache(self) -> None:
        with self._lock:
            self._query_cache.clear()
        self._save_disk_cache()

    def search(self, query: TopicSearchQuery, *, bypass_cache: bool = False) -> TopicSearchResult:
        q = query.normalized()
        if not q.query:
            return TopicSearchResult(items=[], errors=[], from_cache=False)

        cache_key = q.cache_key()
        if not bypass_cache:
            now = time.time()
            with self._lock:
                cached = self._query_cache.get(cache_key)
                if cached is not None and (now - cached[0]) < self._query_ttl:
                    return TopicSearchResult(
                        items=list(cached[1]),
                        errors=list(cached[2]),
                        from_cache=True,
                    )

        matching = [p for p in self._providers if p.matches(q)]
        if not matching:
            return TopicSearchResult(items=[], errors=[], from_cache=False)

        raw_items: list[AudioContribution] = []
        errors: list[str] = []

        def _run_provider(prov: TopicSearchProvider) -> tuple[list[AudioContribution], list[str]]:
            if hasattr(prov, "search_with_errors"):
                return prov.search_with_errors(q)  # type: ignore[attr-defined]
            return (prov.search(q), [])

        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=len(matching), thread_name_prefix="topic-agg"
        )
        fut_to_prov = {pool.submit(_run_provider, prov): prov for prov in matching}
        try:
            done, not_done = concurrent.futures.wait(
                fut_to_prov.keys(), timeout=self._provider_timeout + 1.5
            )
            for fut in done:
                prov = fut_to_prov[fut]
                try:
                    items, prov_errors = fut.result()
                    raw_items.extend(items)
                    errors.extend(prov_errors)
                except ProviderFetchError as exc:
                    errors.append(exc.format_user_message())
                except Exception:
                    errors.append(_("{0}: temporarily unavailable").format(prov.label))
            for fut in not_done:
                prov = fut_to_prov[fut]
                fut.cancel()
                errors.append(_("{0}: timed out").format(prov.label))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        processed = self._dedup_filter_sort(raw_items, q)
        uniq_errors = list(dict.fromkeys(e for e in errors if e))

        # Cache successful searches (or partial hits) so rapid filter switches feel instant
        if processed or not uniq_errors:
            with self._lock:
                self._query_cache[cache_key] = (time.time(), processed, uniq_errors)
            self._save_disk_cache()

        return TopicSearchResult(items=processed, errors=uniq_errors, from_cache=False)

    @staticmethod
    def _dedup_filter_sort(
        items: list[AudioContribution], q: TopicSearchQuery
    ) -> list[AudioContribution]:
        seen_urls: set[str] = set()
        seen_titles: set[tuple[str, str]] = set()
        filtered: list[AudioContribution] = []

        for item in items:
            if not is_safe_https_url(item.audio_url):
                continue
            if q.language and item.language and item.language.lower() != q.language:
                continue
            canon_bc = canonical_broadcaster(item.broadcaster, item.provider_id)
            if q.broadcaster and canon_bc != q.broadcaster:
                continue

            url_key = _clean_audio_url_for_dedup(item.audio_url)
            title_key = (canon_bc.lower(), normalize_search_text(item.title))
            if url_key in seen_urls or (title_key[1] and title_key in seen_titles):
                continue
            seen_urls.add(url_key)
            if title_key[1]:
                seen_titles.add(title_key)
            filtered.append(item)

        if q.sort_mode == "newest":
            filtered.sort(
                key=lambda c: (-iso_sort_timestamp(c.published_at), c.title.lower())
            )
        else:
            # Relevance sort: prefer stronger query match, then public radio over generic podcasts, then newest
            def _rel_key(c: AudioContribution) -> tuple[float, int, float, str]:
                sc = score_contribution_relevance(c, q.query)
                # Slight boost for editorial public radio broadcasts when relevance ties
                pub_bonus = 0 if c.provider_id != "itunes_podcasts" else 1
                return (-sc, pub_bonus, -iso_sort_timestamp(c.published_at), c.title.lower())

            filtered.sort(key=_rel_key)

        return filtered[: q.limit]
