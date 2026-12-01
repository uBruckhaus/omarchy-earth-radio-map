"""Natural Earth world geometry loader, Mercator border projection, and globe texture baker."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cairo

from .globe_math import lat_to_norm_y, lon_to_norm_x
from .map_skins import MapSkin
from .paths import assets_dir

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]


@dataclass(frozen=True)
class MercatorRing:
    """Normalized Web Mercator [0..1] polyline segment with precomputed bounding box."""
    points: tuple[tuple[float, float], ...]
    min_x: float
    max_x: float
    min_y: float
    max_y: float


@dataclass(frozen=True)
class WorldGeometry:
    source: str
    land_rings: tuple[tuple[tuple[float, float], ...], ...]
    border_rings: tuple[tuple[tuple[float, float], ...], ...]
    mercator_borders: tuple[MercatorRing, ...]


def hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.strip().lstrip("#")
    if len(h) != 6:
        return (0.5, 0.5, 0.5)
    try:
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except ValueError:
        return (0.5, 0.5, 0.5)


def blend_rgb(
    a: tuple[float, float, float], b: tuple[float, float, float], t: float
) -> tuple[float, float, float]:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _split_antimeridian(ring: list[list[float]]) -> list[list[tuple[float, float]]]:
    """Split a lon/lat ring wherever consecutive longitudes jump across +/-180."""
    segments: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for pt in ring:
        if len(pt) < 2:
            continue
        lon, lat = float(pt[0]), float(pt[1])
        if cur and abs(lon - cur[-1][0]) > 180.0:
            if len(cur) >= 2:
                segments.append(cur)
            cur = [(lon, lat)]
        else:
            cur.append((lon, lat))
    if len(cur) >= 2:
        segments.append(cur)
    return segments


@lru_cache(maxsize=1)
def load_world_geometry(path: Path | None = None) -> WorldGeometry:
    target = path or (assets_dir() / "world_map.json")
    try:
        with open(target, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return WorldGeometry("Natural Earth", (), (), ())

    land: list[tuple[tuple[float, float], ...]] = []
    for ring in raw.get("land", ()):
        if isinstance(ring, list) and len(ring) >= 3:
            pts = tuple((float(p[0]), float(p[1])) for p in ring if isinstance(p, list) and len(p) >= 2)
            if len(pts) >= 3:
                land.append(pts)

    borders: list[tuple[tuple[float, float], ...]] = []
    merc_borders: list[MercatorRing] = []
    for ring in raw.get("borders", ()):
        if not isinstance(ring, list) or len(ring) < 2:
            continue
        pts = tuple((float(p[0]), float(p[1])) for p in ring if isinstance(p, list) and len(p) >= 2)
        if len(pts) >= 2:
            borders.append(pts)
        for seg in _split_antimeridian(ring):
            mpts = tuple((lon_to_norm_x(lon), lat_to_norm_y(lat)) for lon, lat in seg)
            xs = [p[0] for p in mpts]
            ys = [p[1] for p in mpts]
            merc_borders.append(
                MercatorRing(
                    points=mpts,
                    min_x=min(xs),
                    max_x=max(xs),
                    min_y=min(ys),
                    max_y=max(ys),
                )
            )

    return WorldGeometry(
        source=str(raw.get("source") or "Natural Earth (Public Domain)"),
        land_rings=tuple(land),
        border_rings=tuple(borders),
        mercator_borders=tuple(merc_borders),
    )


def bake_equirectangular_texture(
    skin: MapSkin,
    accent_hex: str,
    width: int = 1024,
    height: int = 512,
) -> tuple[cairo.ImageSurface, object | None]:
    """Render an equirectangular world map into a Cairo ARGB32 surface (+ numpy uint32 view).

    Used by the 3D Atlas Globe raycaster so every skin looks distinct and matches
    the 2D OpenStreetMap skin without reprojecting Web Mercator tiles.
    """
    geom = load_world_geometry()
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surface)

    accent = hex_to_rgb(accent_hex)
    ocean_pole = blend_rgb(hex_to_rgb(skin.globe_ocean_pole), accent, 0.08)
    ocean_eq = blend_rgb(hex_to_rgb(skin.globe_ocean_eq), accent, 0.10)
    land_top = hex_to_rgb(skin.globe_land_top)
    land_bot = hex_to_rgb(skin.globe_land_bot)
    coast = blend_rgb(hex_to_rgb(skin.globe_coast), accent, 0.22)
    border = hex_to_rgb(skin.globe_border)
    grid = hex_to_rgb(skin.globe_grid)

    # 1. Ocean vertical gradient (pole -> equator -> pole)
    pat = cairo.LinearGradient(0, 0, 0, height)
    pat.add_color_stop_rgb(0.0, *ocean_pole)
    pat.add_color_stop_rgb(0.5, *ocean_eq)
    pat.add_color_stop_rgb(1.0, *ocean_pole)
    cr.set_source(pat)
    cr.paint()

    # 2. Lat/Lon graticule every 15 degrees
    cr.set_line_width(0.6)
    cr.set_source_rgba(grid[0], grid[1], grid[2], 0.35)
    for lon in range(-180, 181, 15):
        x = (lon + 180.0) / 360.0 * width
        cr.move_to(x, 0)
        cr.line_to(x, height)
    for lat in range(-75, 76, 15):
        y = (90.0 - lat) / 180.0 * height
        if lat == 0:
            continue
        cr.move_to(0, y)
        cr.line_to(width, y)
    cr.stroke()

    # Subtle equator line
    cr.set_line_width(1.0)
    cr.set_source_rgba(grid[0], grid[1], grid[2], 0.6)
    cr.move_to(0, height * 0.5)
    cr.line_to(width, height * 0.5)
    cr.stroke()

    # 3. Landmasses fill + coastline stroke
    land_pat = cairo.LinearGradient(0, 0, 0, height)
    land_pat.add_color_stop_rgb(0.0, *land_top)
    land_pat.add_color_stop_rgb(0.5, *land_bot)
    land_pat.add_color_stop_rgb(1.0, *land_top)

    def _trace_ring(pts: tuple[tuple[float, float], ...], close: bool) -> None:
        started = False
        prev_lon = 0.0
        for lon, lat in pts:
            x = (lon + 180.0) / 360.0 * width
            y = (90.0 - lat) / 180.0 * height
            if not started:
                cr.move_to(x, y)
                started = True
            elif abs(lon - prev_lon) > 180.0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
            prev_lon = lon
        if close and started:
            cr.close_path()

    for ring in geom.land_rings:
        _trace_ring(ring, close=True)
    cr.set_source(land_pat)
    cr.fill_preserve()
    cr.set_source_rgba(coast[0], coast[1], coast[2], 0.72)
    cr.set_line_width(0.9)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.stroke()

    # 4. Crisp country borders
    cr.set_source_rgba(border[0], border[1], border[2], 0.52)
    cr.set_line_width(0.75)
    for ring in geom.border_rings:
        _trace_ring(ring, close=False)
    cr.stroke()

    surface.flush()

    tex_array = None
    if np is not None:
        buf = surface.get_data()
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((height, width, 4))
        # Store RGB float32 normalized [0..1] in (B, G, R) order for ultra-fast sphere shading
        tex_array = arr[:, :, :3].astype(np.float32) * (1.0 / 255.0)
    return surface, tex_array
