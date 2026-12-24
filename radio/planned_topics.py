"""Planned & upcoming topic search across radio programme guides and podcasts."""

from __future__ import annotations

import concurrent.futures
import datetime as _dt
import re
import threading
import time
from dataclasses import dataclass

from .podcasts import PlannedPodcastItem, PodcastClient, PodcastShow
from .programme import ProgrammeService, fold
from .programme_ai import ProgrammeHit, search_programmes
from .when_parser import Resolved, ref_words

MAX_PLANNED_SUBSCRIBED_FEEDS = 10
MAX_PLANNED_DISCOVERED_FEEDS = 6
MAX_PLANNED_FEED_WORKERS = 3
DEFAULT_TRAILER_MAX_AGE_DAYS = 30

_BROADCASTER_PATTERNS: dict[str, re.Pattern[str]] = {
    "ard": re.compile(r"\b(ard|wdr|ndr|swr|br|hr|mdr|rbb|sr)\b", re.IGNORECASE),
    "dlf": re.compile(r"deutschlandfunk|dlf|deutschlandradio", re.IGNORECASE),
    "bbc": re.compile(r"\bbbc\b", re.IGNORECASE),
    "npr": re.compile(r"\bnpr\b", re.IGNORECASE),
    "radio france": re.compile(r"france|fip|mouv", re.IGNORECASE),
    "orf": re.compile(r"\borf\b|ö1|fm4", re.IGNORECASE),
    "srf": re.compile(r"\bsrf\b", re.IGNORECASE),
    "cbc": re.compile(r"\bcbc\b", re.IGNORECASE),
}


def extract_planned_keywords(query: str) -> list[str]:
    """Extract normalized search tokens from a free-text topic query."""
    folded = fold(query or "")
    if not folded:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for token in folded.split():
        t = token.strip()
        if len(t) >= 2 and t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= 8:
            break
    return out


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


def matches_planned_podcast_item(
    item: PlannedPodcastItem,
    keywords: list[str],
    *,
    language: str = "",
    trailer_max_age_days: int = DEFAULT_TRAILER_MAX_AGE_DAYS,
    now: float | None = None,
) -> bool:
    """Return True if ``item`` is still time-relevant at ``now`` and matches ``keywords``."""
    now_dt = _dt.datetime.fromtimestamp(now if now is not None else time.time(), tz=_dt.timezone.utc)
    lang_filter = (language or "").strip().lower()
    if lang_filter and item.language and item.language.lower() != lang_filter:
        return False

    sched_dt = _parse_iso_utc(item.scheduled_at)
    end_dt = _parse_iso_utc(item.end_at)
    if item.kind in ("live", "pending"):
        if end_dt is not None and end_dt < (now_dt - _dt.timedelta(hours=2)):
            return False
        if end_dt is None and sched_dt is not None and sched_dt < (now_dt - _dt.timedelta(hours=24)):
            return False
    elif item.kind == "scheduled":
        if sched_dt is not None and sched_dt < (now_dt - _dt.timedelta(minutes=5)):
            return False
    elif item.kind == "trailer":
        if sched_dt is not None and sched_dt < (now_dt - _dt.timedelta(days=trailer_max_age_days)):
            return False

    if not keywords:
        return True
    hay = fold(f"{item.title} {item.show_title} {item.summary}")
    for kw in keywords:
        words = ref_words(kw)
        for w in words or (fold(kw),):
            if len(w) >= 2 and w in hay:
                return True
    return False


def sort_planned_podcast_items(items: list[PlannedPodcastItem]) -> list[PlannedPodcastItem]:
    rank = {"live": 0, "pending": 1, "scheduled": 2, "trailer": 3}

    def _key(item: PlannedPodcastItem) -> tuple[int, float]:
        r = rank.get(item.kind, 4)
        dt = _parse_iso_utc(item.scheduled_at)
        ts = dt.timestamp() if dt is not None else 0.0
        if item.kind == "trailer":
            return (r, -ts)
        return (r, ts if ts > 0 else float("inf"))

    return sorted(items, key=_key)


def _key_matches_broadcaster(key: str, service: ProgrammeService, broadcaster: str) -> bool:
    if not broadcaster:
        return True
    bc = broadcaster.strip().lower()
    src = service.registry.source_for_key(key)
    name = src.name if src is not None else ""
    prov = src.provider.id if src is not None else ""
    hay = f"{key} {name} {prov}".lower()
    pat = _BROADCASTER_PATTERNS.get(bc)
    if pat is not None:
        return bool(pat.search(hay))
    return bc in hay


@dataclass
class PlannedTopicSearchResult:
    radio_hits: list[ProgrammeHit]
    podcast_hits: list[PlannedPodcastItem]
    radio_incomplete: bool = False
    podcast_feeds_checked: int = 0
    podcast_had_error: bool = False
    elapsed_ms: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.radio_hits and not self.podcast_hits


def search_planned_podcasts(
    query: str,
    podcast_client: PodcastClient,
    *,
    subscribed_shows: list[PodcastShow] | tuple[PodcastShow, ...] = (),
    language: str = "",
    allow_discovery: bool = True,
    cancel: threading.Event | None = None,
    now: float | None = None,
) -> tuple[list[PlannedPodcastItem], int, bool]:
    """Search subscribed and iTunes-discovered podcast feeds for live/scheduled/trailer items."""
    keywords = extract_planned_keywords(query)
    if not keywords:
        return ([], 0, False)

    feeds_to_check: list[PodcastShow] = []
    seen_feeds: set[str] = set()
    for show in list(subscribed_shows)[:MAX_PLANNED_SUBSCRIBED_FEEDS]:
        if show.feed_url and show.feed_url not in seen_feeds:
            seen_feeds.add(show.feed_url)
            feeds_to_check.append(show)

    had_error = False
    if allow_discovery and (cancel is None or not cancel.is_set()):
        try:
            discovered = podcast_client.search_shows(
                query.strip(),
                language=language,
                limit=MAX_PLANNED_DISCOVERED_FEEDS,
            )
            for show in discovered:
                if len(feeds_to_check) >= MAX_PLANNED_SUBSCRIBED_FEEDS + MAX_PLANNED_DISCOVERED_FEEDS:
                    break
                if show.feed_url and show.feed_url not in seen_feeds:
                    seen_feeds.add(show.feed_url)
                    feeds_to_check.append(show)
        except Exception:
            had_error = True

    if not feeds_to_check or (cancel is not None and cancel.is_set()):
        return ([], 0, had_error)

    found: list[PlannedPodcastItem] = []
    seen_ids: set[str] = set()
    lock = threading.Lock()

    def _check_one(show: PodcastShow) -> None:
        nonlocal had_error
        if cancel is not None and cancel.is_set():
            return
        try:
            feed = podcast_client.load_feed(show.feed_url, fallback_show=show)
            for item in feed.planned_items:
                if not matches_planned_podcast_item(
                    item,
                    keywords,
                    language=language,
                    now=now,
                ):
                    continue
                with lock:
                    if item.id not in seen_ids:
                        seen_ids.add(item.id)
                        found.append(item)
        except Exception:
            with lock:
                had_error = True

    workers = min(MAX_PLANNED_FEED_WORKERS, len(feeds_to_check))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_check_one, show) for show in feeds_to_check]
        for fut in concurrent.futures.as_completed(futures):
            try:
                fut.result()
            except Exception:
                had_error = True

    return (sort_planned_podcast_items(found), len(feeds_to_check), had_error)


def search_planned_topics(
    query: str,
    *,
    programme_service: ProgrammeService | None,
    station_keys: list[str],
    podcast_client: PodcastClient,
    subscribed_shows: list[PodcastShow] | tuple[PodcastShow, ...] = (),
    language: str = "",
    broadcaster: str = "",
    days_ahead: int = 6,
    include_radio: bool = True,
    include_podcasts: bool = True,
    cancel: threading.Event | None = None,
    now_dt: _dt.datetime | None = None,
) -> PlannedTopicSearchResult:
    """Search upcoming radio programmes and planned/live/trailer podcast items."""
    t0 = time.monotonic()
    keywords = extract_planned_keywords(query)
    if not keywords:
        return PlannedTopicSearchResult(radio_hits=[], podcast_hits=[])

    bc = (broadcaster or "").strip()
    want_radio = include_radio and bc.lower() != "podcasts" and programme_service is not None
    want_podcasts = include_podcasts and (not bc or bc.lower() == "podcasts")

    now_local = now_dt or _dt.datetime.now().astimezone()
    now_epoch = int(now_local.timestamp())
    today = now_local.date()

    radio_hits: list[ProgrammeHit] = []
    radio_incomplete = False
    pod_hits: list[PlannedPodcastItem] = []
    pod_checked = 0
    pod_err = False

    def _run_radio() -> None:
        nonlocal radio_hits, radio_incomplete
        if not want_radio or programme_service is None:
            return
        pool_keys = (
            [k for _n, k in programme_service.registry.known_names()]
            if bc
            else station_keys
        )
        keys = [k for k in pool_keys if _key_matches_broadcaster(k, programme_service, bc)]
        if not keys:
            return
        d_to = today + _dt.timedelta(days=max(0, min(6, days_ahead)))
        res = Resolved(
            intent="search_programmes",
            fields={
                "day_from": today.isoformat(),
                "day_to": d_to.isoformat(),
                "keywords": keywords,
                "genres": [],
            },
        )
        sr = search_programmes(res, programme_service, keys, now_local, cancel=cancel)
        radio_hits = [h for h in sr.hits if h.item.end_utc > now_epoch]
        radio_incomplete = bool(sr.skipped)

    def _run_podcasts() -> None:
        nonlocal pod_hits, pod_checked, pod_err
        if not want_podcasts:
            return
        pod_hits, pod_checked, pod_err = search_planned_podcasts(
            query,
            podcast_client,
            subscribed_shows=subscribed_shows,
            language=language,
            cancel=cancel,
            now=now_local.timestamp(),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_r = pool.submit(_run_radio)
        f_p = pool.submit(_run_podcasts)
        f_r.result()
        f_p.result()

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return PlannedTopicSearchResult(
        radio_hits=radio_hits,
        podcast_hits=pod_hits,
        radio_incomplete=radio_incomplete,
        podcast_feeds_checked=pod_checked,
        podcast_had_error=pod_err,
        elapsed_ms=elapsed_ms,
    )
