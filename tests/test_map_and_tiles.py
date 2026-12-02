"""Tests for map_skins allowlist & URL formatting, and world_data geometry & texture baking."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio.map_skins import MAP_SKINS, SKIN_BY_ID, VALID_SKIN_IDS, format_tile_url, skin_from_id
from radio.world_data import (
    _split_antimeridian,
    bake_equirectangular_texture,
    blend_rgb,
    hex_to_rgb,
    load_world_geometry,
)

ALLOWED_TILE_HOSTS = frozenset(
    {
        "tile.openstreetmap.org",
        "server.arcgisonline.com",
        "a.tile.opentopomap.org",
    }
)


class TestMapSkins(unittest.TestCase):
    def test_allowlist_and_templates(self) -> None:
        self.assertEqual(len(MAP_SKINS), len(SKIN_BY_ID))
        self.assertEqual(VALID_SKIN_IDS, {"dark", "osm", "light", "satellite", "hybrid", "terrain"})
        for skin in MAP_SKINS:
            parsed = urlparse(skin.tile_url)
            self.assertEqual(parsed.scheme, "https")
            self.assertIn(parsed.hostname, ALLOWED_TILE_HOSTS)
            self.assertTrue(skin.attribution.strip())
            self.assertGreaterEqual(skin.max_zoom, 16)
            if skin.overlay_url is not None:
                op = urlparse(skin.overlay_url)
                self.assertEqual(op.scheme, "https")
                self.assertIn(op.hostname, ALLOWED_TILE_HOSTS)

    def test_skin_from_id_fallback(self) -> None:
        self.assertEqual(skin_from_id("satellite").id, "satellite")
        self.assertEqual(skin_from_id("unknown", prefer_dark=True).id, "dark")
        self.assertEqual(skin_from_id("unknown", prefer_dark=False).id, "light")
        self.assertEqual(skin_from_id(None, prefer_dark=False).id, "light")

    def test_format_tile_url(self) -> None:
        # Standard {z}/{x}/{y} with negative x wrap
        osm_url = format_tile_url(SKIN_BY_ID["osm"].tile_url, 3, -1, 2)
        self.assertEqual(osm_url, "https://tile.openstreetmap.org/3/7/2.png")

        # Esri uses {z}/{y}/{x} ordering
        sat_url = format_tile_url(SKIN_BY_ID["satellite"].tile_url, 4, 5, 6)
        self.assertTrue(sat_url.endswith("/tile/4/6/5"))

        # Wrap x >= 2^z
        osm_url = format_tile_url(SKIN_BY_ID["osm"].tile_url, 2, 6, 1)
        self.assertTrue(osm_url.endswith("/2/2/1.png"))
        dark_url = format_tile_url(SKIN_BY_ID["dark"].tile_url, 2, 6, 1)
        self.assertTrue(dark_url.endswith("/tile/2/1/2"))

        # Invalid inputs raise ValueError
        for args in (
            (-1, 0, 0),
            (20, 0, 0),
            (2, 0, -1),
            (2, 0, 4),
            ("2", 0, 0),
            (2, 1.2, 0),
        ):
            with self.assertRaises(ValueError):
                format_tile_url(SKIN_BY_ID["osm"].tile_url, *args)  # type: ignore[arg-type]


class TestWorldData(unittest.TestCase):
    def test_color_helpers_and_antimeridian_split(self) -> None:
        self.assertEqual(hex_to_rgb("#ff0080"), (1.0, 0.0, 128 / 255.0))
        self.assertEqual(hex_to_rgb("invalid"), (0.5, 0.5, 0.5))
        self.assertEqual(blend_rgb((0.0, 0.0, 0.0), (1.0, 0.5, 0.25), 0.5), (0.5, 0.25, 0.125))

        ring = [[175.0, -16.0], [179.0, -16.5], [-179.0, -17.0], [-175.0, -17.5]]
        segs = _split_antimeridian(ring)
        self.assertEqual(len(segs), 2)
        self.assertEqual(len(segs[0]), 2)
        self.assertEqual(len(segs[1]), 2)

    def test_world_geometry_loads_land_and_borders(self) -> None:
        geom = load_world_geometry()
        self.assertIn("Natural Earth", geom.source)
        self.assertGreater(len(geom.land_rings), 50)
        self.assertGreater(len(geom.border_rings), 50)
        self.assertGreater(len(geom.mercator_borders), 50)
        for ring in geom.mercator_borders:
            self.assertGreaterEqual(len(ring.points), 2)
            self.assertTrue(-1e-9 <= ring.min_x <= ring.max_x <= 1.0 + 1e-9)
            self.assertTrue(-1e-9 <= ring.min_y <= ring.max_y <= 1.0 + 1e-9)

    def test_equirectangular_texture_baking_non_empty_and_distinct(self) -> None:
        dark_surf, dark_arr = bake_equirectangular_texture(SKIN_BY_ID["dark"], "#89b4fa", width=256, height=128)
        self.assertEqual(dark_surf.get_width(), 256)
        self.assertEqual(dark_surf.get_height(), 128)

        raw = bytes(dark_surf.get_data())
        self.assertEqual(len(raw), 256 * 128 * 4)
        # Must contain multiple distinct pixel colors (ocean gradient, landmasses, coastlines, borders)
        pixels = {raw[i : i + 4] for i in range(0, len(raw), 16)}
        self.assertGreater(len(pixels), 20)

        # Light skin must bake to a visibly different surface than dark skin
        voy_surf, voy_arr = bake_equirectangular_texture(SKIN_BY_ID["light"], "#3b82f6", width=256, height=128)
        self.assertNotEqual(raw, bytes(voy_surf.get_data()))

        # If numpy is installed, verify float32 (H, W, 3) normalized array
        if dark_arr is not None:
            self.assertEqual(dark_arr.shape, (128, 256, 3))
            self.assertGreater(float(dark_arr.max() - dark_arr.min()), 0.05)
            self.assertIsNotNone(voy_arr)


if __name__ == "__main__":
    unittest.main()
