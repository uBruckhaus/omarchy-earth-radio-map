"""Category, continent, and multi-token search filtering for RadioStation lists."""

from __future__ import annotations

from .categories import category_from_id, normalize_search_text
from .continents import CONTINENT_IDS
from .station import RadioStation


def filter_stations(
    stations: list[RadioStation],
    *,
    category_id: str = "all",
    query: str = "",
    continent_id: str | None = None,
) -> list[RadioStation]:
    cat = category_from_id(category_id)
    bit = cat.bit
    tokens = [t for t in normalize_search_text(query).split() if t]
    filter_cont = continent_id if continent_id in CONTINENT_IDS else None

    if bit == 0 and not tokens and filter_cont is None:
        return list(stations)

    out: list[RadioStation] = []
    for st in stations:
        if filter_cont is not None and st.continent != filter_cont:
            continue
        if bit != 0 and (st.category_mask & bit) == 0:
            continue
        if tokens:
            idx = st.search_index
            if not all(tok in idx for tok in tokens):
                continue
        out.append(st)
    return out


def merge_stations(*lists: list[RadioStation]) -> list[RadioStation]:
    """Merge multiple station lists deduplicating by UUID and stream URL, sorted by votes."""
    seen_uuids: set[str] = set()
    seen_urls: set[str] = set()
    merged: list[RadioStation] = []
    for group in lists:
        for st in group:
            if st.uuid in seen_uuids or st.stream_url in seen_urls:
                continue
            seen_uuids.add(st.uuid)
            seen_urls.add(st.stream_url)
            merged.append(st)
    merged.sort(key=lambda s: (-s.votes, -s.click_count, s.name.lower()))
    return merged
