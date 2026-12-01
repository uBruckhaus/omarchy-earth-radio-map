"""Allowlisted OpenStreetMap & Earth map skins with attribution and globe palettes.

All tile URLs are strictly allowlisted templates (no user-controlled URLs).
No proprietary third-party map brand names are used in the UI.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MapSkin:
    id: str
    label_key: str
    tile_url: str
    overlay_url: str | None
    attribution: str
    max_zoom: int
    is_dark: bool
    border_rgba: tuple[float, float, float, float]
    # 3D Atlas Globe equirectangular palette for matching skin look
    globe_ocean_pole: str
    globe_ocean_eq: str
    globe_land_top: str
    globe_land_bot: str
    globe_coast: str
    globe_border: str
    globe_grid: str
    globe_halo: str
    # Disk-cache folder per tile source, so skins that share a source share the cache
    base_cache: str = ""
    overlay_cache: str = ""
    # Text-free imagery: load one zoom level deeper on HiDPI screens for sharp pixels
    hidpi_base: bool = False


MAP_SKINS: tuple[MapSkin, ...] = (
    MapSkin(
        id="dark",
        label_key="Dark",
        tile_url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        overlay_url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
        attribution="© Esri, HERE, Garmin · © OpenStreetMap contributors",
        max_zoom=16,
        is_dark=True,
        border_rgba=(0.56, 0.76, 0.98, 0.45),
        globe_ocean_pole="#060e1a",
        globe_ocean_eq="#0d1f36",
        globe_land_top="#203044",
        globe_land_bot="#162231",
        globe_coast="#4e78a8",
        globe_border="#6fa4dc",
        globe_grid="#294362",
        globe_halo="#3882f6",
        base_cache="esri_dark",
        overlay_cache="esri_dark_labels",
        hidpi_base=True,
    ),
    MapSkin(
        id="osm",
        label_key="Standard OSM",
        tile_url="https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        overlay_url=None,
        attribution="© OpenStreetMap contributors",
        max_zoom=18,
        is_dark=False,
        border_rgba=(0.35, 0.22, 0.55, 0.52),
        globe_ocean_pole="#84badc",
        globe_ocean_eq="#aad3df",
        globe_land_top="#f2efe9",
        globe_land_bot="#dce8cb",
        globe_coast="#4b83a8",
        globe_border="#7c5b9e",
        globe_grid="#7aa9c4",
        globe_halo="#38bdf8",
        base_cache="osm",
    ),
    MapSkin(
        id="light",
        label_key="Light",
        tile_url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        overlay_url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
        attribution="© Esri, HERE, Garmin · © OpenStreetMap contributors",
        max_zoom=16,
        is_dark=False,
        border_rgba=(0.25, 0.30, 0.38, 0.42),
        globe_ocean_pole="#cfdce6",
        globe_ocean_eq="#e3ebf1",
        globe_land_top="#f7f7f6",
        globe_land_bot="#e9ecef",
        globe_coast="#8798a8",
        globe_border="#6e7f90",
        globe_grid="#bac8d4",
        globe_halo="#93c5fd",
        base_cache="esri_light",
        overlay_cache="esri_light_labels",
        hidpi_base=True,
    ),
    MapSkin(
        id="satellite",
        label_key="Satellite",
        tile_url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        overlay_url=None,
        attribution="© Esri, Maxar, Earthstar Geographics",
        max_zoom=17,
        is_dark=True,
        border_rgba=(1.0, 0.92, 0.45, 0.65),
        globe_ocean_pole="#041529",
        globe_ocean_eq="#0a2e52",
        globe_land_top="#2f5233",
        globe_land_bot="#4d683b",
        globe_coast="#68a885",
        globe_border="#facc15",
        globe_grid="#1c4a73",
        globe_halo="#22d3ee",
        base_cache="satellite",
        hidpi_base=True,
    ),
    MapSkin(
        id="hybrid",
        label_key="Hybrid",
        tile_url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        overlay_url="https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
        attribution="© Esri, Maxar, Earthstar Geographics, HERE, Garmin",
        max_zoom=17,
        is_dark=True,
        border_rgba=(1.0, 0.90, 0.38, 0.72),
        globe_ocean_pole="#051326",
        globe_ocean_eq="#0c2a4d",
        globe_land_top="#294c38",
        globe_land_bot="#3e6242",
        globe_coast="#7ec8a0",
        globe_border="#fde047",
        globe_grid="#1e4970",
        globe_halo="#38bdf8",
        base_cache="satellite",
        overlay_cache="esri_places",
        hidpi_base=True,
    ),
    MapSkin(
        id="terrain",
        label_key="Terrain",
        tile_url="https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
        overlay_url=None,
        attribution="© OpenTopoMap (CC-BY-SA) · © OpenStreetMap contributors",
        max_zoom=16,
        is_dark=False,
        border_rgba=(0.55, 0.22, 0.18, 0.55),
        globe_ocean_pole="#6b9ec2",
        globe_ocean_eq="#9ec6de",
        globe_land_top="#c4d69c",
        globe_land_bot="#d8c392",
        globe_coast="#587b64",
        globe_border="#8b3a2b",
        globe_grid="#7aa0b8",
        globe_halo="#34d399",
        base_cache="terrain",
    ),
)

SKIN_BY_ID: dict[str, MapSkin] = {s.id: s for s in MAP_SKINS}
VALID_SKIN_IDS = frozenset(SKIN_BY_ID)


def skin_from_id(skin_id: str | None, *, prefer_dark: bool = True) -> MapSkin:
    if skin_id and skin_id in SKIN_BY_ID:
        return SKIN_BY_ID[skin_id]
    return SKIN_BY_ID["dark" if prefer_dark else "light"]


def format_tile_url(template: str, z: int, x: int, y: int) -> str:
    """Safely format an allowlisted tile URL template using strictly integer coordinates."""
    if not (isinstance(z, int) and isinstance(x, int) and isinstance(y, int)):
        raise ValueError("Tile coordinates must be integers")
    if z < 0 or z > 19:
        raise ValueError("Zoom out of range")
    n = 1 << z
    if y < 0 or y >= n:
        raise ValueError("Tile y out of range")
    wrapped_x = x % n
    return template.format(z=z, x=wrapped_x, y=y)
