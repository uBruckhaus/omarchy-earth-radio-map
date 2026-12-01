"""Continent view presets, ISO-3166 country-to-continent table, and country centroids.

Using an explicit country-code lookup table avoids bounding-box errors on
transcontinental nations (Russia, Turkey, Egypt, Panama) and overseas territories.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class ContinentView:
    id: str
    label_key: str
    short_label: str
    center_lat: float
    center_lon: float
    osm_zoom: float
    is_globe: bool = False
    shortcut_index: int = 1


VIEW_TABS: tuple[ContinentView, ...] = (
    ContinentView("atlas", "Atlas 3D", "3D", 30.0, 10.0, 2.2, is_globe=True, shortcut_index=1),
    ContinentView("world", "World", "World", 20.0, 10.0, 2.3, is_globe=False, shortcut_index=2),
    ContinentView("europe", "Europe", "EU", 51.0, 11.0, 4.3, is_globe=False, shortcut_index=3),
    ContinentView("north_america", "North America", "NA", 40.0, -98.0, 3.6, is_globe=False, shortcut_index=4),
    ContinentView("south_america", "South America", "SA", -18.0, -60.0, 3.6, is_globe=False, shortcut_index=5),
    ContinentView("asia", "Asia", "AS", 32.0, 96.0, 3.5, is_globe=False, shortcut_index=6),
    ContinentView("africa", "Africa", "AF", 2.0, 20.0, 3.5, is_globe=False, shortcut_index=7),
    # Centered around 158E so Australia, NZ, Fiji, and Pacific islands stay together
    # across the 180-degree antimeridian.
    ContinentView("oceania", "Oceania", "OC", -23.0, 158.0, 3.9, is_globe=False, shortcut_index=8),
)

VIEW_BY_ID: dict[str, ContinentView] = {v.id: v for v in VIEW_TABS}
CONTINENT_IDS = frozenset({"europe", "north_america", "south_america", "asia", "africa", "oceania"})


def view_from_id(view_id: str | None) -> ContinentView:
    return VIEW_BY_ID.get(view_id or "atlas", VIEW_TABS[0])


# ISO-3166-1 alpha-2 -> continent id
COUNTRY_TO_CONTINENT: dict[str, str] = {
    # Europe
    **{c: "europe" for c in (
        "AD", "AL", "AT", "AX", "BA", "BE", "BG", "BY", "CH", "CY", "CZ", "DE",
        "DK", "EE", "ES", "FI", "FO", "FR", "GB", "GG", "GI", "GR", "HR", "HU",
        "IE", "IM", "IS", "IT", "JE", "LI", "LT", "LU", "LV", "MC", "MD", "ME",
        "MK", "MT", "NL", "NO", "PL", "PT", "RO", "RS", "RU", "SE", "SI", "SJ",
        "SK", "SM", "UA", "VA", "XK",
    )},
    # North America (incl. Central America & Caribbean)
    **{c: "north_america" for c in (
        "AG", "AI", "AW", "BB", "BL", "BM", "BQ", "BS", "BZ", "CA", "CR", "CU",
        "CW", "DM", "DO", "GD", "GL", "GP", "GT", "HN", "HT", "JM", "KN", "KY",
        "LC", "MF", "MQ", "MS", "MX", "NI", "PA", "PM", "PR", "SV", "SX", "TC",
        "TT", "US", "VC", "VG", "VI",
    )},
    # South America
    **{c: "south_america" for c in (
        "AR", "BO", "BR", "CL", "CO", "EC", "FK", "GF", "GY", "PE", "PY", "SR",
        "UY", "VE",
    )},
    # Asia
    **{c: "asia" for c in (
        "AE", "AF", "AM", "AZ", "BD", "BH", "BN", "BT", "CC", "CN", "CX", "GE",
        "HK", "ID", "IL", "IN", "IO", "IQ", "IR", "JO", "JP", "KG", "KH", "KP",
        "KR", "KW", "KZ", "LA", "LB", "LK", "MM", "MN", "MO", "MV", "MY", "NP",
        "OM", "PH", "PK", "PS", "QA", "SA", "SG", "SY", "TH", "TJ", "TL", "TM",
        "TR", "TW", "UZ", "VN", "YE",
    )},
    # Africa
    **{c: "africa" for c in (
        "AO", "BF", "BI", "BJ", "BW", "CD", "CF", "CG", "CI", "CM", "CV", "DJ",
        "DZ", "EG", "EH", "ER", "ET", "GA", "GH", "GM", "GN", "GQ", "GW", "KE",
        "KM", "LR", "LS", "LY", "MA", "MG", "ML", "MR", "MU", "MW", "MZ", "NA",
        "NE", "NG", "RE", "RW", "SC", "SD", "SH", "SL", "SN", "SO", "SS", "ST",
        "SZ", "TD", "TG", "TN", "TZ", "UG", "YT", "ZA", "ZM", "ZW",
    )},
    # Oceania
    **{c: "oceania" for c in (
        "AS", "AU", "CK", "FJ", "FM", "GU", "KI", "MH", "MP", "NC", "NF", "NR",
        "NU", "NZ", "PF", "PG", "PN", "PW", "SB", "TK", "TO", "TV", "UM", "VU",
        "WF", "WS",
    )},
}


# Representative country centroids (lat, lon) for placing geo-less Radio Browser
# stations cleanly on the map with deterministic jitter.
COUNTRY_CENTROIDS: dict[str, tuple[float, float]] = {
    "US": (39.8, -98.6), "CA": (56.1, -106.3), "MX": (23.6, -102.5), "CU": (21.5, -77.8),
    "CR": (9.7, -83.8), "PA": (8.5, -80.8), "JM": (18.1, -77.3), "DO": (18.7, -70.2),
    "PR": (18.2, -66.6), "GT": (15.8, -90.2), "HN": (15.2, -86.2), "SV": (13.8, -88.9),
    "NI": (12.9, -85.2), "TT": (10.7, -61.2), "BS": (25.0, -77.4), "BB": (13.2, -59.5),
    "BR": (-14.2, -51.9), "AR": (-38.4, -63.6), "CL": (-35.7, -71.5), "CO": (4.6, -74.3),
    "PE": (-9.2, -75.0), "VE": (6.4, -66.6), "EC": (-1.8, -78.2), "UY": (-32.5, -55.8),
    "PY": (-23.4, -58.4), "BO": (-16.3, -63.6), "GY": (4.9, -58.9), "SR": (3.9, -56.0),
    "DE": (51.2, 10.4), "FR": (46.2, 2.2), "GB": (54.0, -2.0), "IT": (42.5, 12.6),
    "ES": (40.5, -3.7), "PT": (39.4, -8.2), "NL": (52.1, 5.3), "BE": (50.5, 4.5),
    "CH": (46.8, 8.2), "AT": (47.5, 14.5), "PL": (51.9, 19.1), "CZ": (49.8, 15.5),
    "SK": (48.7, 19.7), "HU": (47.2, 19.5), "RO": (45.9, 25.0), "BG": (42.7, 25.5),
    "GR": (39.1, 21.8), "SE": (60.1, 18.6), "NO": (60.5, 8.5), "FI": (61.9, 25.7),
    "DK": (56.3, 9.5), "IE": (53.4, -8.2), "IS": (64.9, -19.0), "UA": (48.4, 31.2),
    "RU": (58.0, 56.0), "BY": (53.7, 27.9), "LT": (55.2, 23.9), "LV": (56.9, 24.6),
    "EE": (58.6, 25.0), "HR": (45.1, 15.2), "RS": (44.0, 21.0), "SI": (46.2, 15.0),
    "BA": (43.9, 17.7), "AL": (41.2, 20.2), "MK": (41.6, 21.7), "ME": (42.7, 19.4),
    "LU": (49.8, 6.1), "MT": (35.9, 14.4), "CY": (35.1, 33.4), "MD": (47.4, 28.4),
    "TR": (39.0, 35.2), "JP": (36.2, 138.3), "KR": (35.9, 127.8), "CN": (35.9, 104.2),
    "TW": (23.7, 121.0), "HK": (22.3, 114.2), "IN": (20.6, 79.0), "ID": (-0.8, 113.9),
    "TH": (15.9, 100.9), "VN": (14.1, 108.3), "PH": (12.9, 121.8), "MY": (4.2, 101.9),
    "SG": (1.35, 103.8), "PK": (30.4, 69.3), "BD": (23.7, 90.4), "LK": (7.9, 80.8),
    "NP": (28.4, 84.1), "IR": (32.4, 53.7), "IQ": (33.2, 43.7), "SA": (23.9, 45.1),
    "AE": (23.4, 53.8), "IL": (31.0, 34.8), "JO": (30.6, 36.2), "LB": (33.9, 35.9),
    "KZ": (48.0, 66.9), "UZ": (41.4, 64.6), "GE": (42.3, 43.4), "AM": (40.1, 45.0),
    "AZ": (40.1, 47.6), "MN": (46.9, 103.8), "MM": (21.9, 95.9), "KH": (12.6, 104.9),
    "QA": (25.4, 51.2), "KW": (29.3, 47.5), "OM": (21.5, 55.9), "BH": (26.0, 50.6),
    "ZA": (-30.6, 22.9), "EG": (26.8, 30.8), "NG": (9.1, 8.7), "KE": (-0.0, 37.9),
    "MA": (31.8, -7.1), "DZ": (28.0, 1.7), "TN": (33.9, 9.5), "GH": (7.9, -1.0),
    "ET": (9.1, 40.5), "TZ": (-6.4, 34.9), "UG": (1.4, 32.3), "SN": (14.5, -14.5),
    "CI": (7.5, -5.5), "CM": (7.4, 12.4), "AO": (-11.2, 17.9), "MZ": (-18.7, 35.5),
    "ZW": (-19.0, 29.2), "ZM": (-13.1, 27.8), "NA": (-22.9, 18.5), "BW": (-22.3, 24.7),
    "MG": (-18.8, 46.9), "MU": (-20.3, 57.6), "RW": (-1.9, 29.9), "SD": (12.9, 30.2),
    "LY": (26.3, 17.2), "CD": (-4.0, 21.8), "ML": (17.6, -4.0), "BF": (12.2, -1.6),
    "AU": (-25.3, 133.8), "NZ": (-40.9, 174.9), "FJ": (-17.7, 178.1), "PG": (-6.3, 143.9),
    "NC": (-20.9, 165.6), "PF": (-17.7, -149.4), "WS": (-13.8, -172.1), "TO": (-21.2, -175.2),
    "VU": (-15.4, 166.9), "SB": (-9.6, 160.2), "GU": (13.4, 144.8), "KI": (1.4, 173.0),
}


def continent_for_station(country_code: str, lat: float | None, lon: float | None) -> str:
    """Resolve continent id from ISO country code first, then fallback to coordinates."""
    cc = (country_code or "").strip().upper()
    if cc in COUNTRY_TO_CONTINENT:
        # Split transcontinental Russia by Ural longitude (~60E) when exact geo is known.
        if cc == "RU" and lon is not None and lon > 60.0:
            return "asia"
        return COUNTRY_TO_CONTINENT[cc]
    if lat is None or lon is None:
        return "world"
    if lon >= 110.0 and lat <= -8.0:
        return "oceania"
    if lon <= -135.0 and lat <= 25.0:
        return "oceania"
    if lon < -25.0:
        return "north_america" if lat >= 12.0 else "south_america"
    if lat >= 35.0 and -25.0 <= lon <= 60.0:
        return "europe"
    if lat < 35.0 and -20.0 <= lon <= 52.0:
        return "africa"
    return "asia"


def estimated_coords_for_country(country_code: str, seed_key: str) -> tuple[float, float] | None:
    """Deterministic jittered country-centroid coordinates for stations lacking GPS tags."""
    cc = (country_code or "").strip().upper()
    center = COUNTRY_CENTROIDS.get(cc)
    if center is None:
        return None
    digest = hashlib.sha256(seed_key.encode("utf-8", "replace")).digest()
    angle = (int.from_bytes(digest[0:2], "big") / 65535.0) * 2.0 * math.pi
    radius = 0.25 + (int.from_bytes(digest[2:4], "big") / 65535.0) * 1.45
    lat = max(-80.0, min(80.0, center[0] + math.sin(angle) * radius * 0.7))
    lon = center[1] + math.cos(angle) * radius
    if lon > 180.0:
        lon -= 360.0
    elif lon < -180.0:
        lon += 360.0
    return (lat, lon)
