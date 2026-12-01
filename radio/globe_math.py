"""3D orthographic globe math, Web Mercator projection, and spatial clustering."""

from __future__ import annotations

import datetime
import math
from dataclasses import dataclass

from .station import RadioStation

DEG2RAD = math.pi / 180.0
RAD2DEG = 180.0 / math.pi
MERCATOR_MAX_LAT = 85.05112878


def wrap_lon(lon: float) -> float:
    x = ((lon + 180.0) % 360.0) - 180.0
    return 180.0 if x == -180.0 and lon > 0 else x


def shortest_lon_delta(from_lon: float, to_lon: float) -> float:
    return ((to_lon - from_lon + 540.0) % 360.0) - 180.0


def clamp_lat(lat: float, limit: float = 82.0) -> float:
    return max(-limit, min(limit, lat))


# --- Web Mercator helpers (normalized [0, 1] world space) ---

def lon_to_norm_x(lon: float) -> float:
    return (lon + 180.0) / 360.0


def lat_to_norm_y(lat: float) -> float:
    clamped = max(-MERCATOR_MAX_LAT, min(MERCATOR_MAX_LAT, lat))
    rad = clamped * DEG2RAD
    val = (1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) * 0.5
    return max(0.0, min(1.0, val))


def norm_x_to_lon(nx: float) -> float:
    return wrap_lon(nx * 360.0 - 180.0)


def norm_y_to_lat(ny: float) -> float:
    clamped = max(0.0, min(1.0, ny))
    n = math.pi * (1.0 - 2.0 * clamped)
    return math.atan(math.sinh(n)) * RAD2DEG


# --- Orthographic 3D Globe camera ---

@dataclass
class GlobeCamera:
    center_lat: float = 30.0
    center_lon: float = 10.0
    zoom: float = 1.05

    def clamped(self) -> GlobeCamera:
        return GlobeCamera(
            center_lat=clamp_lat(self.center_lat, 82.0),
            center_lon=wrap_lon(self.center_lon),
            zoom=max(0.85, min(6.0, self.zoom)),
        )

    @staticmethod
    def lerp(a: GlobeCamera, b: GlobeCamera, t: float) -> GlobeCamera:
        t = max(0.0, min(1.0, t))
        return GlobeCamera(
            center_lat=a.center_lat + (b.center_lat - a.center_lat) * t,
            center_lon=wrap_lon(a.center_lon + shortest_lon_delta(a.center_lon, b.center_lon) * t),
            zoom=a.zoom + (b.zoom - a.zoom) * t,
        ).clamped()

    def radius(self, width: float, height: float) -> float:
        return min(width, height) * 0.43 * self.zoom

    def project(
        self, lat: float, lon: float, cx: float, cy: float, radius: float
    ) -> tuple[float, float, float] | None:
        """Project (lat, lon) onto screen (x, y, depth_z). Returns None if behind limb."""
        la = lat * DEG2RAD
        lo = lon * DEG2RAD
        cla = math.cos(la)
        x = cla * math.sin(lo)
        y = math.sin(la)
        z = cla * math.cos(lo)

        clon = self.center_lon * DEG2RAD
        clat = self.center_lat * DEG2RAD
        cos_lo, sin_lo = math.cos(clon), math.sin(clon)
        cos_la, sin_la = math.cos(clat), math.sin(clat)

        # Rotate Y by -center_lon
        x1 = x * cos_lo - z * sin_lo
        z1 = x * sin_lo + z * cos_lo
        # Rotate X by +center_lat
        y2 = y * cos_la - z1 * sin_la
        z2 = y * sin_la + z1 * cos_la

        if z2 <= 0.02:
            return None
        return (cx + x1 * radius, cy - y2 * radius, z2)

    def unproject(
        self, sx: float, sy: float, cx: float, cy: float, radius: float
    ) -> tuple[float, float] | None:
        """Inverse orthographic projection from screen (sx, sy) to (lat, lon)."""
        if radius <= 1.0:
            return None
        px = (sx - cx) / radius
        py = (cy - sy) / radius
        r2 = px * px + py * py
        if r2 > 1.0:
            return None
        pz = math.sqrt(max(0.0, 1.0 - r2))

        clon = self.center_lon * DEG2RAD
        clat = self.center_lat * DEG2RAD
        cos_lo, sin_lo = math.cos(clon), math.sin(clon)
        cos_la, sin_la = math.cos(clat), math.sin(clat)

        # Inverse rotate X by -center_lat
        y1 = py * cos_la + pz * sin_la
        z1 = -py * sin_la + pz * cos_la
        # Inverse rotate Y by +center_lon
        x0 = px * cos_lo + z1 * sin_lo
        z0 = -px * sin_lo + z1 * cos_lo

        lat = math.asin(max(-1.0, min(1.0, y1))) * RAD2DEG
        lon = math.atan2(x0, z0) * RAD2DEG
        return (lat, wrap_lon(lon))


# --- Spatial clustering (shared by Globe and OSM Map) ---

@dataclass(frozen=True)
class StationCluster:
    lat: float
    lon: float
    stations: tuple[RadioStation, ...]

    @property
    def count(self) -> int:
        return len(self.stations)

    @property
    def primary(self) -> RadioStation:
        return self.stations[0]


def globe_zoom_tier(zoom: float) -> int:
    if zoom < 1.35:
        return 0
    if zoom < 2.1:
        return 1
    if zoom < 3.4:
        return 2
    if zoom < 4.8:
        return 3
    return 4


def _cell_deg_for_globe_tier(tier: int) -> float:
    return (4.2, 2.2, 1.05, 0.45, 0.16)[max(0, min(4, tier))]


def _cell_deg_for_osm_zoom(zoom_level: int) -> float:
    # Smoothly tighten grid as user zooms into OpenStreetMap (z=2..14+)
    if zoom_level <= 2:
        return 7.0
    if zoom_level == 3:
        return 4.0
    if zoom_level == 4:
        return 2.0
    if zoom_level == 5:
        return 1.0
    if zoom_level == 6:
        return 0.5
    if zoom_level == 7:
        return 0.25
    if zoom_level == 8:
        return 0.12
    if zoom_level == 9:
        return 0.05
    if zoom_level == 10:
        return 0.02
    return 0.005


def cluster_stations_by_cell(stations: list[RadioStation], cell_deg: float) -> list[StationCluster]:
    """Group geo-tagged stations into spherical mean clusters for clean rendering."""
    buckets: dict[tuple[int, int], list[RadioStation]] = {}
    for st in stations:
        if not st.has_geo or st.lat is None or st.lon is None:
            continue
        lat_cell = math.floor((st.lat + 90.0) / cell_deg)
        cos_lat = max(0.18, abs(math.cos(st.lat * DEG2RAD)))
        lon_step = cell_deg / cos_lat
        lon_cell = math.floor((st.lon + 180.0) / lon_step)
        buckets.setdefault((lat_cell, lon_cell), []).append(st)

    clusters: list[StationCluster] = []
    for members in buckets.values():
        members.sort(key=lambda s: (-s.votes, -s.click_count, s.name.lower()))
        if len(members) == 1:
            s = members[0]
            clusters.append(StationCluster(s.lat or 0.0, s.lon or 0.0, (s,)))
            continue
        # 3D unit-sphere vector mean avoids antimeridian (+/-180) averaging bugs
        sx = sy = sz = 0.0
        for s in members:
            la = (s.lat or 0.0) * DEG2RAD
            lo = (s.lon or 0.0) * DEG2RAD
            cla = math.cos(la)
            sx += cla * math.cos(lo)
            sy += cla * math.sin(lo)
            sz += math.sin(la)
        norm = math.sqrt(sx * sx + sy * sy + sz * sz) or 1.0
        mean_lat = math.asin(max(-1.0, min(1.0, sz / norm))) * RAD2DEG
        mean_lon = math.atan2(sy / norm, sx / norm) * RAD2DEG
        clusters.append(StationCluster(mean_lat, wrap_lon(mean_lon), tuple(members)))

    # Paint larger clusters on top
    clusters.sort(key=lambda c: c.count)
    return clusters


def cluster_for_globe(stations: list[RadioStation], zoom: float) -> list[StationCluster]:
    return cluster_stations_by_cell(stations, _cell_deg_for_globe_tier(globe_zoom_tier(zoom)))


def cluster_for_osm(stations: list[RadioStation], zoom: float) -> list[StationCluster]:
    return cluster_stations_by_cell(stations, _cell_deg_for_osm_zoom(int(round(zoom))))


# --- Solar position (live Day/Night terminator) & spherical distance ---

def subsolar_point(utc_dt: datetime.datetime | None = None) -> tuple[float, float]:
    """Return approximate subsolar (lat_deg, lon_deg) for the given UTC time."""
    dt = utc_dt if utc_dt is not None else datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    doy = dt.timetuple().tm_yday
    utc_hours = dt.hour + dt.minute / 60.0 + dt.second / 3600.0
    # Fractional year gamma (radians)
    gamma = (2.0 * math.pi / 365.0) * (doy - 1 + (utc_hours - 12.0) / 24.0)
    # Solar declination (Spencer 1971 approximation, accurate to ~0.1 deg)
    decl_rad = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.00148 * math.sin(3.0 * gamma)
    )
    # Equation of time in minutes
    eq_time = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    lat_deg = decl_rad * RAD2DEG
    lon_deg = wrap_lon(180.0 - (utc_hours * 15.0 + eq_time * 0.25))
    return (lat_deg, lon_deg)


def subsolar_vector(utc_dt: datetime.datetime | None = None) -> tuple[float, float, float]:
    """Unit vector pointing toward the live Sun in Earth world coordinates (x, y, z)."""
    lat_deg, lon_deg = subsolar_point(utc_dt)
    la = lat_deg * DEG2RAD
    lo = lon_deg * DEG2RAD
    cla = math.cos(la)
    return (cla * math.sin(lo), math.sin(la), cla * math.cos(lo))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two geographic points."""
    p1 = lat1 * DEG2RAD
    p2 = lat2 * DEG2RAD
    dp = (lat2 - lat1) * DEG2RAD
    dl = (lon2 - lon1) * DEG2RAD
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl * 0.5) ** 2
    return 6371.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
