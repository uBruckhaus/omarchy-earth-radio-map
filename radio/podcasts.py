"""Hardened podcast show discovery, RSS feed parsing, favorites, subscriptions, and resume progress.

Security invariants:
- All network calls go through ``radio.net.fetch`` (HTTPS-only, pinned public IPs, bounded reads).
- XML feeds are validated with ``parse_safe_xml`` (blocks DOCTYPE/ENTITY in all encodings, incl. UTF-16).
- Remote cover images are never fetched or rendered.
- All untrusted text is stripped of HTML/control chars and capped.
- Persistence uses O_NOFOLLOW reads and atomic 0o600 writes in ``podcasts.json``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .net import fetch as net_fetch
from .paths import atomic_write_json, podcasts_file, read_json_file
from .station import finite_float, sanitize_text
from .topic_search import (
    AudioContribution,
    MAX_RESPONSE_BYTES,
    _child_text,
    _close_truncated_rss,
    is_safe_https_url,
    parse_date_to_iso,
    parse_duration_seconds,
    parse_safe_xml,
    strip_html,
)

MAX_PODCAST_SUBSCRIPTIONS = 200
MAX_PODCAST_FAVORITES = 200
MAX_PODCAST_PROGRESS = 500
MAX_PODCAST_STORE_BYTES = 4 * 1024 * 1024
MAX_PODCAST_FEED_EPISODES = 100
MAX_PODCAST_FEED_CACHE = 30
PODCAST_FEED_CACHE_TTL_SEC = 600.0
_ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
_ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
_ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_COUNTRY_FOR_LANG = {"de": "DE", "en": "GB", "fr": "FR", "es": "ES", "it": "IT", "pt": "PT", "nl": "NL", "pl": "PL"}
_APPLE_PODCAST_ID_RE = re.compile(r"/id(\d{4,15})(?:[/?#]|$)")
_APPLE_PODCAST_COUNTRY_RE = re.compile(r"^/([a-zA-Z]{2})/podcast/")
_APPLE_EPISODE_ID_RE = re.compile(r"^\d{4,18}$")


MAX_PLANNED_PODCAST_ITEMS = 40


def _children_local(parent: Any, local_name: str) -> list[Any]:
    suffix = f"}}{local_name}"
    return [
        child
        for child in parent
        if isinstance(child.tag, str) and (child.tag == local_name or child.tag.endswith(suffix))
    ]


def _child_local_text(parent: Any, *local_names: str) -> str:
    for name in local_names:
        for child in _children_local(parent, name):
            text = (child.text or "").strip()
            if text:
                return text
    return ""


def _parse_iso_utc(raw: str) -> _dt.datetime | None:
    if not raw:
        return None
    try:
        dt = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc)
    except ValueError:
        return None


def _extract_audio_url(node: Any) -> str:
    for enc in _children_local(node, "enclosure"):
        url = (enc.attrib.get("url") or "").strip()
        mime = (enc.attrib.get("type") or "").strip().lower()
        if is_safe_https_url(url) and (
            not mime
            or mime.startswith("audio/")
            or "mpeg" in mime
            or "mp4" in mime
            or "ogg" in mime
        ):
            return url
    for alt in _children_local(node, "alternateEnclosure"):
        mime = (alt.attrib.get("type") or "").strip().lower()
        if mime and not (
            mime.startswith("audio/")
            or "mpeg" in mime
            or "mp4" in mime
            or "ogg" in mime
            or "mpegurl" in mime
        ):
            continue
        for src in _children_local(alt, "source"):
            uri = (src.attrib.get("uri") or "").strip()
            if is_safe_https_url(uri):
                return uri
    return ""


def _extract_content_link(node: Any) -> str:
    for cl in _children_local(node, "contentLink"):
        href = (cl.attrib.get("href") or "").strip()
        if is_safe_https_url(href):
            return href
    link_raw = _child_local_text(node, "link")
    return link_raw if is_safe_https_url(link_raw) else ""


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:16]


def podcast_progress_key(contribution: AudioContribution) -> str:
    audio = (contribution.audio_url or "").strip()
    if audio:
        return f"url-{_short_hash(audio)}"
    return contribution.id


@dataclass(frozen=True)
class PodcastShow:
    id: str
    title: str
    feed_url: str
    author: str = ""
    description: str = ""
    episode_count: int = 0

    @staticmethod
    def id_for_feed(feed_url: str) -> str:
        return f"show-{_short_hash(feed_url.strip())}"

    def bounded(self) -> "PodcastShow":
        url = self.feed_url.strip()
        return PodcastShow(
            id=self.id_for_feed(url),
            title=sanitize_text(self.title, 200),
            feed_url=url,
            author=sanitize_text(self.author, 150),
            description=sanitize_text(self.description, 400),
            episode_count=max(0, min(100_000, int(self.episode_count or 0))),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "feed_url": self.feed_url,
        }
        if self.author:
            out["author"] = self.author
        if self.description:
            out["description"] = self.description
        if self.episode_count > 0:
            out["episode_count"] = self.episode_count
        return out

    @staticmethod
    def from_dict(raw: Any) -> "PodcastShow | None":
        if not isinstance(raw, dict):
            return None
        feed_url = str(raw.get("feed_url") or raw.get("feedUrl") or "").strip()
        if not is_safe_https_url(feed_url) or len(feed_url) > 1024:
            return None
        title = sanitize_text(raw.get("title"), 200)
        if not title:
            return None
        raw_count = raw.get("episode_count") or raw.get("episodeCount") or 0
        if isinstance(raw_count, bool):
            count = 0
        elif isinstance(raw_count, int):
            count = max(0, min(100_000, raw_count))
        else:
            f_count = finite_float(raw_count)
            count = max(0, min(100_000, int(f_count))) if f_count is not None else 0
        return PodcastShow(
            id=PodcastShow.id_for_feed(feed_url),
            title=title,
            feed_url=feed_url,
            author=sanitize_text(raw.get("author"), 150),
            description=sanitize_text(raw.get("description"), 400),
            episode_count=count,
        )


@dataclass(frozen=True)
class PodcastProgress:
    key: str
    position_sec: float
    duration_sec: float = 0.0
    completed: bool = False
    updated_at: str = ""
    contribution_id: str = ""
    title: str = ""
    broadcaster: str = ""
    show_title: str = ""
    audio_url: str = ""
    web_url: str = ""
    provider_id: str = "podcast_rss"

    @property
    def fraction(self) -> float:
        if self.completed:
            return 1.0
        if self.duration_sec <= 0:
            return 0.0
        return max(0.0, min(1.0, self.position_sec / self.duration_sec))

    @property
    def can_resume(self) -> bool:
        return (
            not self.completed
            and self.position_sec >= 5.0
            and (self.duration_sec <= 0 or self.position_sec < self.duration_sec - 3.0)
        )

    def to_contribution(self) -> AudioContribution | None:
        if not self.title or not is_safe_https_url(self.audio_url):
            return None
        cid = self.contribution_id or self.key
        web = self.web_url if is_safe_https_url(self.web_url) else ""
        dur_int = (
            int(round(self.duration_sec))
            if (math.isfinite(self.duration_sec) and self.duration_sec > 0)
            else 0
        )
        return AudioContribution(
            id=cid,
            title=self.title,
            broadcaster=self.broadcaster,
            show_title=self.show_title,
            duration_sec=min(7 * 86400, dur_int),
            audio_url=self.audio_url,
            web_url=web,
            provider_id=self.provider_id or "podcast_rss",
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "position_sec": round(self.position_sec, 1),
            "updated_at": self.updated_at,
        }
        if self.duration_sec > 0:
            out["duration_sec"] = round(self.duration_sec, 1)
        if self.completed:
            out["completed"] = True
        if self.contribution_id:
            out["contribution_id"] = self.contribution_id
        if self.title:
            out["title"] = self.title
        if self.broadcaster:
            out["broadcaster"] = self.broadcaster
        if self.show_title:
            out["show_title"] = self.show_title
        if self.audio_url:
            out["audio_url"] = self.audio_url
        if self.web_url:
            out["web_url"] = self.web_url
        if self.provider_id:
            out["provider_id"] = self.provider_id
        return out

    @staticmethod
    def from_dict(raw: Any) -> "PodcastProgress | None":
        if not isinstance(raw, dict):
            return None
        key = sanitize_text(raw.get("key"), 120)
        if not key:
            return None
        pos_raw = raw.get("position_sec")
        dur_raw = raw.get("duration_sec")
        pos = None if isinstance(pos_raw, str) else finite_float(pos_raw)
        if pos is None or pos < 0:
            return None
        if dur_raw is None:
            dur = 0.0
        else:
            dur = None if isinstance(dur_raw, str) else finite_float(dur_raw)
            if dur is None or dur < 0:
                return None
        pos = min(pos, 7 * 86400.0)
        dur = min(dur, 7 * 86400.0)
        audio = str(raw.get("audio_url") or "").strip()
        if audio and not is_safe_https_url(audio):
            return None
        web = str(raw.get("web_url") or "").strip()
        if web and not is_safe_https_url(web):
            web = ""
        return PodcastProgress(
            key=key,
            position_sec=pos,
            duration_sec=dur,
            completed=raw.get("completed") is True,
            updated_at=sanitize_text(raw.get("updated_at"), 64),
            contribution_id=sanitize_text(raw.get("contribution_id"), 120),
            title=sanitize_text(raw.get("title"), 200),
            broadcaster=sanitize_text(raw.get("broadcaster"), 120),
            show_title=sanitize_text(raw.get("show_title"), 200),
            audio_url=audio,
            web_url=web,
            provider_id=sanitize_text(raw.get("provider_id"), 40) or "podcast_rss",
        )


@dataclass(frozen=True)
class PlannedPodcastItem:
    """Live, upcoming, scheduled, or trailer podcast item parsed from RSS.

    Kept separate from playable ``episodes`` so unreleased or browser-only items
    never enter normal playback queues or resume history.
    """

    id: str
    kind: str  # "live" | "pending" | "scheduled" | "trailer"
    title: str
    show_title: str
    feed_url: str
    summary: str = ""
    scheduled_at: str = ""
    end_at: str = ""
    audio_url: str = ""
    web_url: str = ""
    language: str = ""
    duration_sec: int = 0

    @property
    def has_playable_audio(self) -> bool:
        return self.kind in ("live", "trailer") and is_safe_https_url(self.audio_url)

    def to_contribution(self) -> AudioContribution | None:
        if not self.has_playable_audio:
            return None
        return AudioContribution(
            id=self.id,
            title=self.title,
            broadcaster=self.show_title,
            show_title=self.show_title,
            summary=self.summary,
            published_at=self.scheduled_at,
            duration_sec=self.duration_sec,
            language=self.language,
            audio_url=self.audio_url,
            web_url=self.web_url,
            provider_id="podcast_rss",
        )


@dataclass(frozen=True)
class PodcastFeedResult:
    show: PodcastShow
    episodes: list[AudioContribution]
    planned_items: tuple[PlannedPodcastItem, ...] = ()
    from_cache: bool = False


@dataclass(frozen=True)
class ApplePodcastRef:
    podcast_id: str
    country_code: str = ""
    episode_id: str = ""
    canonical_url: str = ""


@dataclass(frozen=True)
class ApplePodcastResolution:
    show: PodcastShow | None = None
    episode_id: str = ""
    web_fallback_url: str = ""
    error: str = ""


def parse_apple_podcast_url(raw_url: str) -> ApplePodcastRef | None:
    """Parse an HTTPS podcasts.apple.com (or itunes.apple.com/.../podcast/...) URL."""
    trimmed = str(raw_url or "").strip()
    if not trimmed or len(trimmed) > 1024 or not is_safe_https_url(trimmed):
        return None
    try:
        parsed = urllib.parse.urlparse(trimmed)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host != "podcasts.apple.com" and not (
        host == "itunes.apple.com" and "/podcast/" in path.lower()
    ):
        return None
    id_match = _APPLE_PODCAST_ID_RE.search(path)
    if not id_match:
        return None
    podcast_id = id_match.group(1)
    country_match = _APPLE_PODCAST_COUNTRY_RE.match(path)
    country_code = country_match.group(1).lower() if country_match else ""
    qs = urllib.parse.parse_qs(parsed.query)
    raw_ep = (qs.get("i") or [""])[0].strip()
    episode_id = raw_ep if _APPLE_EPISODE_ID_RE.match(raw_ep) else ""
    canonical_path = f"/{country_code}/podcast/id{podcast_id}" if country_code else f"/podcast/id{podcast_id}"
    canonical_url = f"https://podcasts.apple.com{canonical_path}"
    if episode_id:
        canonical_url = f"{canonical_url}?i={episode_id}"
    return ApplePodcastRef(
        podcast_id=podcast_id,
        country_code=country_code,
        episode_id=episode_id,
        canonical_url=canonical_url,
    )


class PodcastStore:
    """Stores favorite podcasts, subscriptions, and episode resume progress in podcasts.json."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or podcasts_file()
        self._favorites: list[PodcastShow] = []
        self._subscriptions: list[PodcastShow] = []
        self._progress: dict[str, PodcastProgress] = {}
        self.load()

    @property
    def favorites(self) -> list[PodcastShow]:
        return list(self._favorites)

    @property
    def subscriptions(self) -> list[PodcastShow]:
        return list(self._subscriptions)

    def load(self) -> None:
        raw = read_json_file(self._path, max_bytes=MAX_PODCAST_STORE_BYTES)
        favs: list[PodcastShow] = []
        seen_fav: set[str] = set()
        subs: list[PodcastShow] = []
        seen_sub: set[str] = set()
        progress: dict[str, PodcastProgress] = {}
        if isinstance(raw, dict):
            if isinstance(raw.get("favorites"), list):
                for entry in raw["favorites"][:MAX_PODCAST_FAVORITES]:
                    show = PodcastShow.from_dict(entry)
                    if show is not None and show.id not in seen_fav:
                        seen_fav.add(show.id)
                        favs.append(show)
            if isinstance(raw.get("subscriptions"), list):
                for entry in raw["subscriptions"][:MAX_PODCAST_SUBSCRIPTIONS]:
                    show = PodcastShow.from_dict(entry)
                    if show is not None and show.id not in seen_sub:
                        seen_sub.add(show.id)
                        subs.append(show)
            if isinstance(raw.get("progress"), list):
                for entry in raw["progress"][:MAX_PODCAST_PROGRESS]:
                    prog = PodcastProgress.from_dict(entry)
                    if prog is not None:
                        progress[prog.key] = prog
        self._favorites = favs
        self._subscriptions = subs
        self._progress = progress

    def save(self) -> None:
        entries = sorted(
            self._progress.values(),
            key=lambda p: p.updated_at,
            reverse=True,
        )[:MAX_PODCAST_PROGRESS]
        payload = {
            "version": 1,
            "favorites": [s.to_dict() for s in self._favorites[:MAX_PODCAST_FAVORITES]],
            "subscriptions": [s.to_dict() for s in self._subscriptions[:MAX_PODCAST_SUBSCRIPTIONS]],
            "progress": [p.to_dict() for p in entries],
        }
        try:
            atomic_write_json(self._path, payload, mode=0o600)
        except OSError:
            pass

    def is_favorite(self, show_id: str) -> bool:
        return any(s.id == show_id for s in self._favorites)

    def toggle_favorite(self, show: PodcastShow) -> bool:
        safe = show.bounded()
        for idx, existing in enumerate(self._favorites):
            if existing.id == safe.id:
                self._favorites.pop(idx)
                self.save()
                return False
        if len(self._favorites) >= MAX_PODCAST_FAVORITES:
            return False
        self._favorites.append(safe)
        self.save()
        return True

    def is_subscribed(self, show_id: str) -> bool:
        return any(s.id == show_id for s in self._subscriptions)

    def subscribe(self, show: PodcastShow) -> bool:
        safe = show.bounded()
        for idx, existing in enumerate(self._subscriptions):
            if existing.id == safe.id:
                self._subscriptions[idx] = safe
                self.save()
                return True
        if len(self._subscriptions) >= MAX_PODCAST_SUBSCRIPTIONS:
            return False
        self._subscriptions.append(safe)
        self.save()
        return True

    def unsubscribe(self, show_id: str) -> bool:
        for idx, existing in enumerate(self._subscriptions):
            if existing.id == show_id:
                self._subscriptions.pop(idx)
                self.save()
                return True
        return False

    def progress_for(self, contribution: AudioContribution) -> PodcastProgress | None:
        return self._progress.get(podcast_progress_key(contribution))

    def record_progress(
        self,
        contribution: AudioContribution,
        position_sec: float,
        *,
        duration_sec: float = 0.0,
    ) -> bool:
        if not is_safe_https_url(contribution.audio_url):
            return False
        if not isinstance(position_sec, (int, float)) or isinstance(position_sec, bool):
            return False
        pos_f = float(position_sec)
        if not math.isfinite(pos_f) or pos_f < 5.0:
            return False
        dur_in = float(duration_sec or contribution.duration_sec or 0.0)
        dur = max(0.0, min(7 * 86400.0, dur_in)) if math.isfinite(dur_in) else 0.0
        pos = max(0.0, min(pos_f, dur if dur > 0 else 7 * 86400.0))
        key = podcast_progress_key(contribution)
        completed = dur > 0 and pos >= dur - 5.0
        now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
        self._progress[key] = PodcastProgress(
            key=key,
            position_sec=pos,
            duration_sec=dur,
            completed=completed,
            updated_at=now_iso,
            contribution_id=contribution.id,
            title=sanitize_text(contribution.title, 200),
            broadcaster=sanitize_text(contribution.broadcaster, 120),
            show_title=sanitize_text(contribution.show_title, 200),
            audio_url=contribution.audio_url.strip(),
            web_url=contribution.web_url if is_safe_https_url(contribution.web_url) else "",
            provider_id=contribution.provider_id or "podcast_rss",
        )
        self._prune_progress()
        self.save()
        return True

    def _prune_progress(self) -> None:
        if len(self._progress) <= MAX_PODCAST_PROGRESS:
            return
        keep = sorted(
            self._progress.values(),
            key=lambda p: p.updated_at,
            reverse=True,
        )[:MAX_PODCAST_PROGRESS]
        self._progress = {p.key: p for p in keep}

    def mark_completed(
        self,
        contribution: AudioContribution,
        *,
        duration_sec: float = 0.0,
    ) -> None:
        if not is_safe_https_url(contribution.audio_url):
            return
        dur_in = float(duration_sec or contribution.duration_sec or 0.0)
        dur = max(0.0, min(7 * 86400.0, dur_in)) if math.isfinite(dur_in) else 0.0
        key = podcast_progress_key(contribution)
        now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
        self._progress[key] = PodcastProgress(
            key=key,
            position_sec=dur,
            duration_sec=dur,
            completed=True,
            updated_at=now_iso,
            contribution_id=contribution.id,
            title=sanitize_text(contribution.title, 200),
            broadcaster=sanitize_text(contribution.broadcaster, 120),
            show_title=sanitize_text(contribution.show_title, 200),
            audio_url=contribution.audio_url.strip(),
            web_url=contribution.web_url if is_safe_https_url(contribution.web_url) else "",
            provider_id=contribution.provider_id or "podcast_rss",
        )
        self._prune_progress()
        self.save()

    def resumable_entries(self, limit: int = 10) -> list[PodcastProgress]:
        items = [p for p in self._progress.values() if p.can_resume and p.to_contribution() is not None]
        items.sort(key=lambda p: p.updated_at, reverse=True)
        return items[:limit]


class PodcastClient:
    """Fetches podcast show searches (iTunes API) and RSS episode lists safely."""

    def __init__(
        self,
        *,
        fetcher: Callable[..., bytes] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._fetch = fetcher or net_fetch
        self._clock = clock or time.monotonic
        self._cache: dict[str, tuple[float, PodcastFeedResult]] = {}
        self._apple_cache: dict[str, tuple[float, ApplePodcastResolution]] = {}
        self._cache_lock = threading.Lock()

    def resolve_apple_podcast_url(self, raw_url: str) -> ApplePodcastResolution:
        """Resolve an Apple Podcasts URL to a subscribable RSS PodcastShow."""
        ref = parse_apple_podcast_url(raw_url)
        if ref is None:
            return ApplePodcastResolution(error="Not a valid https://podcasts.apple.com/ link.")
        cache_key = f"{ref.country_code}:{ref.podcast_id}"
        now = self._clock()
        with self._cache_lock:
            cached = self._apple_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < PODCAST_FEED_CACHE_TTL_SEC:
                res = cached[1]
                return ApplePodcastResolution(
                    show=res.show,
                    episode_id=ref.episode_id,
                    web_fallback_url=res.web_fallback_url,
                    error=res.error,
                )
        params = {"id": ref.podcast_id, "entity": "podcast"}
        if ref.country_code:
            params["country"] = ref.country_code.upper()
        url = f"{_ITUNES_LOOKUP_URL}?{urllib.parse.urlencode(params)}"
        raw = self._fetch(url, max_bytes=MAX_RESPONSE_BYTES, timeout=10.0, allow_truncate=False)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            return ApplePodcastResolution(
                episode_id=ref.episode_id,
                web_fallback_url=ref.canonical_url,
                error="Invalid response from Apple Podcasts lookup.",
            )
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            return ApplePodcastResolution(
                episode_id=ref.episode_id,
                web_fallback_url=ref.canonical_url,
                error="Podcast not found on Apple Podcasts.",
            )
        match: dict[str, Any] | None = None
        for entry in results:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "").lower()
            wrapper = str(entry.get("wrapperType") or "").lower()
            if kind == "podcast" or wrapper == "track":
                match = entry
                break
        if match is None:
            return ApplePodcastResolution(
                episode_id=ref.episode_id,
                web_fallback_url=ref.canonical_url,
                error="Podcast not found on Apple Podcasts.",
            )
        feed_url = str(match.get("feedUrl") or "").strip()
        view_url = str(match.get("collectionViewUrl") or "").strip()
        safe_view_url = view_url if is_safe_https_url(view_url) else ref.canonical_url
        if not is_safe_https_url(feed_url):
            fallback = ApplePodcastResolution(
                episode_id=ref.episode_id,
                web_fallback_url=safe_view_url,
                error="This Apple Podcast does not publish a public RSS feed.",
            )
            self._store_apple_cache(cache_key, now, fallback)
            return fallback
        title = sanitize_text(match.get("collectionName") or match.get("trackName"), 200)
        ep_count = match.get("trackCount")
        show = PodcastShow(
            id=PodcastShow.id_for_feed(feed_url),
            title=title or f"Apple Podcast {ref.podcast_id}",
            feed_url=feed_url,
            author=sanitize_text(match.get("artistName"), 150),
            episode_count=int(ep_count) if isinstance(ep_count, int) and not isinstance(ep_count, bool) and ep_count > 0 else 0,
        ).bounded()
        resolved = ApplePodcastResolution(
            show=show,
            episode_id=ref.episode_id,
            web_fallback_url=safe_view_url,
        )
        self._store_apple_cache(cache_key, now, resolved)
        return resolved

    def _store_apple_cache(self, key: str, now: float, result: ApplePodcastResolution) -> None:
        with self._cache_lock:
            if len(self._apple_cache) >= MAX_PODCAST_FEED_CACHE:
                oldest_key = min(self._apple_cache, key=lambda k: self._apple_cache[k][0])
                self._apple_cache.pop(oldest_key, None)
            self._apple_cache[key] = (now, result)

    def search_shows(self, query: str, *, language: str = "", limit: int = 15) -> list[PodcastShow]:
        q = (query or "").strip()
        if not q:
            return []
        params = {
            "term": q[:120],
            "entity": "podcast",
            "limit": str(max(1, min(25, int(limit)))),
        }
        country = _COUNTRY_FOR_LANG.get((language or "").strip().lower())
        if country:
            params["country"] = country
        url = f"{_ITUNES_SEARCH_URL}?{urllib.parse.urlencode(params)}"
        raw = self._fetch(url, max_bytes=MAX_RESPONSE_BYTES, timeout=10.0, allow_truncate=False)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            return []
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        shows: list[PodcastShow] = []
        seen: set[str] = set()
        for entry in results[:25]:
            if not isinstance(entry, dict):
                continue
            feed_url = str(entry.get("feedUrl") or "").strip()
            if not is_safe_https_url(feed_url):
                continue
            title = sanitize_text(entry.get("collectionName") or entry.get("trackName"), 200)
            if not title:
                continue
            show_id = PodcastShow.id_for_feed(feed_url)
            if show_id in seen:
                continue
            seen.add(show_id)
            ep_count = entry.get("trackCount")
            shows.append(
                PodcastShow(
                    id=show_id,
                    title=title,
                    feed_url=feed_url,
                    author=sanitize_text(entry.get("artistName"), 150),
                    episode_count=int(ep_count) if isinstance(ep_count, int) and not isinstance(ep_count, bool) and ep_count > 0 else 0,
                )
            )
        return shows

    def load_feed(
        self,
        feed_url: str,
        *,
        fallback_show: PodcastShow | None = None,
        force_refresh: bool = False,
    ) -> PodcastFeedResult:
        url = (feed_url or "").strip()
        if not is_safe_https_url(url):
            raise ValueError("Only public https:// podcast RSS feed URLs are supported.")
        now = self._clock()
        if not force_refresh:
            with self._cache_lock:
                cached = self._cache.get(url)
                if cached is not None and (now - cached[0]) < PODCAST_FEED_CACHE_TTL_SEC:
                    return PodcastFeedResult(
                        show=cached[1].show,
                        episodes=cached[1].episodes,
                        planned_items=cached[1].planned_items,
                        from_cache=True,
                    )
        raw = self._fetch(url, max_bytes=MAX_RESPONSE_BYTES, timeout=12.0, allow_truncate=True)
        result = self.parse_feed(raw, url, fallback_show=fallback_show, now=time.time())
        with self._cache_lock:
            if len(self._cache) >= MAX_PODCAST_FEED_CACHE:
                oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
                self._cache.pop(oldest_key, None)
            self._cache[url] = (now, result)
        return result

    @staticmethod
    def parse_feed(
        raw_bytes: bytes,
        feed_url: str,
        *,
        fallback_show: PodcastShow | None = None,
        now: float | None = None,
    ) -> PodcastFeedResult:
        now_dt = _dt.datetime.fromtimestamp(now if now is not None else time.time(), tz=_dt.timezone.utc)
        bounded_raw = raw_bytes[:MAX_RESPONSE_BYTES]
        cleaned = _close_truncated_rss(bounded_raw)
        root = parse_safe_xml(cleaned, max_bytes=MAX_RESPONSE_BYTES + 64)
        channel = root.find("channel") if root.tag != "channel" else root
        if channel is None:
            show = fallback_show or PodcastShow(
                id=PodcastShow.id_for_feed(feed_url),
                title="Podcast",
                feed_url=feed_url,
            )
            return PodcastFeedResult(show=show.bounded(), episodes=[], planned_items=())

        ch_title = sanitize_text(_child_text(channel, "title"), 200) or (fallback_show.title if fallback_show else "Podcast")
        ch_author = sanitize_text(
            _child_text(channel, f"{{{_ITUNES_NS}}}author", "author"),
            150,
        ) or (fallback_show.author if fallback_show else "")
        ch_desc = strip_html(
            _child_text(channel, f"{{{_ITUNES_NS}}}summary", "description"),
            400,
        ) or (fallback_show.description if fallback_show else "")
        ch_link_raw = _child_local_text(channel, "link")
        ch_link = ch_link_raw if is_safe_https_url(ch_link_raw) else ""
        ch_lang = sanitize_text(_child_local_text(channel, "language"), 16).lower()[:2]

        episodes: list[AudioContribution] = []
        planned_items: list[PlannedPodcastItem] = []
        seen_planned: set[str] = set()

        # Podcasting 2.0 <podcast:liveItem status="pending|live" start="..." end="...">
        for live_node in _children_local(channel, "liveItem"):
            if len(planned_items) >= MAX_PLANNED_PODCAST_ITEMS:
                break
            status = (live_node.attrib.get("status") or "").strip().lower()
            if status not in ("live", "pending"):
                continue
            start_iso = parse_date_to_iso(live_node.attrib.get("start") or "")
            end_iso = parse_date_to_iso(live_node.attrib.get("end") or "")
            start_dt = _parse_iso_utc(start_iso)
            end_dt = _parse_iso_utc(end_iso)
            if end_dt is not None and end_dt < (now_dt - _dt.timedelta(hours=2)):
                continue
            if end_dt is None and start_dt is not None and start_dt < (now_dt - _dt.timedelta(hours=24)):
                continue
            title = sanitize_text(_child_local_text(live_node, "title"), 200)
            if not title:
                continue
            guid = _child_local_text(live_node, "guid") or f"{title}|{start_iso or status}"
            pid = f"pod-plan-{_short_hash(feed_url + '|live|' + guid)}"
            if pid in seen_planned:
                continue
            seen_planned.add(pid)
            summary = strip_html(_child_local_text(live_node, "description", "summary"), 360)
            audio_url = _extract_audio_url(live_node)
            web_url = _extract_content_link(live_node) or ch_link
            planned_items.append(
                PlannedPodcastItem(
                    id=pid,
                    kind=status,
                    title=title,
                    show_title=ch_title,
                    feed_url=feed_url,
                    summary=summary,
                    scheduled_at=start_iso,
                    end_at=end_iso,
                    audio_url=audio_url,
                    web_url=web_url,
                    language=ch_lang,
                )
            )

        for node in channel.findall("item"):
            if len(episodes) >= MAX_PODCAST_FEED_EPISODES and len(planned_items) >= MAX_PLANNED_PODCAST_ITEMS:
                break
            audio_url = _extract_audio_url(node)
            title = sanitize_text(_child_text(node, "title"), 200)
            if not title:
                continue
            summary = strip_html(
                _child_text(node, f"{{{_ITUNES_NS}}}summary", "description", f"{{{_ITUNES_NS}}}subtitle"),
                360,
            )
            pub_iso = parse_date_to_iso(_child_text(node, "pubDate"))
            pub_dt = _parse_iso_utc(pub_iso)
            dur_sec = parse_duration_seconds(_child_text(node, f"{{{_ITUNES_NS}}}duration"))
            link_raw = _child_text(node, "link")
            web_url = link_raw if is_safe_https_url(link_raw) else ch_link
            guid = _child_text(node, "guid")
            ep_type = (_child_local_text(node, "episodeType") or "").strip().lower()
            is_future = pub_dt is not None and pub_dt > (now_dt + _dt.timedelta(minutes=5))

            if is_future:
                if len(planned_items) < MAX_PLANNED_PODCAST_ITEMS:
                    pid = f"pod-plan-{_short_hash(feed_url + '|sched|' + (guid or audio_url or title))}"
                    if pid not in seen_planned:
                        seen_planned.add(pid)
                        planned_items.append(
                            PlannedPodcastItem(
                                id=pid,
                                kind="scheduled",
                                title=title,
                                show_title=ch_title,
                                feed_url=feed_url,
                                summary=summary,
                                scheduled_at=pub_iso,
                                audio_url=audio_url,
                                web_url=web_url,
                                language=ch_lang,
                                duration_sec=dur_sec,
                            )
                        )
                continue

            if ep_type == "trailer" and len(planned_items) < MAX_PLANNED_PODCAST_ITEMS:
                pid = f"pod-plan-{_short_hash(feed_url + '|trailer|' + (guid or audio_url or title))}"
                if pid not in seen_planned:
                    seen_planned.add(pid)
                    planned_items.append(
                        PlannedPodcastItem(
                            id=pid,
                            kind="trailer",
                            title=title,
                            show_title=ch_title,
                            feed_url=feed_url,
                            summary=summary,
                            scheduled_at=pub_iso,
                            audio_url=audio_url,
                            web_url=web_url,
                            language=ch_lang,
                            duration_sec=dur_sec,
                        )
                    )

            if not audio_url or len(episodes) >= MAX_PODCAST_FEED_EPISODES:
                continue
            ep_id = f"pod-{_short_hash((guid or audio_url) + '|' + title)}"
            episodes.append(
                AudioContribution(
                    id=ep_id,
                    title=title,
                    broadcaster=ch_author or ch_title,
                    show_title=ch_title,
                    summary=summary,
                    published_at=pub_iso,
                    duration_sec=dur_sec,
                    audio_url=audio_url,
                    web_url=web_url,
                    provider_id="podcast_rss",
                )
            )
        show = PodcastShow(
            id=PodcastShow.id_for_feed(feed_url),
            title=ch_title,
            feed_url=feed_url,
            author=ch_author,
            description=ch_desc,
            episode_count=len(episodes) or (fallback_show.episode_count if fallback_show else 0),
        ).bounded()
        return PodcastFeedResult(show=show, episodes=episodes, planned_items=tuple(planned_items))
