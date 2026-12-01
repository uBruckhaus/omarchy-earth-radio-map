"""Category, continent, and multi-token search filtering for RadioStation lists."""

from __future__ import annotations

from .categories import category_from_id, normalize_search_text
from .continents import CONTINENT_IDS
from .globe_math import haversine_km
from .station import RadioStation

SORT_MODES = ("popular", "bitrate", "name", "nearest")


def filter_stations(
    stations: list[RadioStation],
    *,
    category_id: str = "all",
    query: str = "",
    continent_id: str | None = None,
    hd_only: bool = False,
    exact_geo_only: bool = False,
) -> list[RadioStation]:
    cat = category_from_id(category_id)
    bit = cat.bit
    tokens = [t for t in normalize_search_text(query).split() if t]
    filter_cont = continent_id if continent_id in CONTINENT_IDS else None

    if bit == 0 and not tokens and filter_cont is None and not hd_only and not exact_geo_only:
        return list(stations)

    out: list[RadioStation] = []
    for st in stations:
        if filter_cont is not None and st.continent != filter_cont:
            continue
        if bit != 0 and (st.category_mask & bit) == 0:
            continue
        if hd_only and st.bitrate < 128:
            continue
        if exact_geo_only and (not st.has_geo or st.estimated_geo):
            continue
        if tokens:
            idx = st.search_index
            if not all(tok in idx for tok in tokens):
                continue
        out.append(st)
    return out


def sort_stations(
    stations: list[RadioStation],
    *,
    sort_by: str = "popular",
    center_lat: float | None = None,
    center_lon: float | None = None,
) -> list[RadioStation]:
    out = list(stations)
    if sort_by == "bitrate":
        out.sort(key=lambda s: (-s.bitrate, -s.votes, s.display_name.lower()))
    elif sort_by == "name":
        out.sort(key=lambda s: (s.display_name.lower(), -s.votes))
    elif sort_by == "nearest" and center_lat is not None and center_lon is not None:
        def _dist_key(s: RadioStation) -> tuple[int, float, int]:
            if s.has_geo and s.lat is not None and s.lon is not None:
                return (0, haversine_km(center_lat, center_lon, s.lat, s.lon), -s.votes)
            return (1, 1e9, -s.votes)

        out.sort(key=_dist_key)
    else:
        out.sort(key=lambda s: (-s.votes, -s.click_count, s.display_name.lower()))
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
