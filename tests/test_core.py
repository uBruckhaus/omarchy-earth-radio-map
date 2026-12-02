"""Core unit tests for station, categories, continents, filter_engine, globe_math, stores, and i18n."""

from __future__ import annotations

import ast
import csv
import datetime
import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import i18n
from radio.categories import (
    CATEGORIES,
    CATEGORY_BY_ID,
    category_from_id,
    compute_category_mask,
    normalize_search_text,
)
from radio.continents import (
    COUNTRY_CENTROIDS,
    COUNTRY_TO_CONTINENT,
    VIEW_TABS,
    continent_for_station,
    estimated_coords_for_country,
    view_from_id,
)
from radio.filter_engine import filter_stations, merge_stations, sort_stations
from radio.globe_math import (
    GlobeCamera,
    clamp_lat,
    cluster_for_globe,
    cluster_for_osm,
    cluster_stations_by_cell,
    globe_zoom_tier,
    haversine_km,
    lat_to_norm_y,
    lon_to_norm_x,
    norm_x_to_lon,
    norm_y_to_lat,
    shortest_lon_delta,
    subsolar_point,
    subsolar_vector,
    wrap_lon,
)
from radio.map_skins import MAP_SKINS
from radio.mpris import (
    IFACE_PLAYER,
    IFACE_PROPS,
    IFACE_ROOT,
    OBJECT_PATH,
    MprisService,
    playback_status_to_mpris,
)
from radio.mpv_player import PlaybackSnapshot
from radio.playlist_io import (
    create_custom_station,
    export_json_file,
    export_m3u_file,
    export_songs_csv,
    import_playlist_file,
    lookup_song_url,
    parse_json_favorites,
    parse_m3u,
    parse_pls,
)
from radio.station import RadioStation, clean_country, is_safe_stream_url, sanitize_text
from radio.stores import (
    DEFAULT_SETTINGS,
    MAX_SONG_LOG_ITEMS,
    FavoritesStore,
    LastStationStore,
    SettingsStore,
    SongLogEntry,
    SongLogStore,
)


def _make_station(
    uuid: str = "st-1",
    name: str = "Test FM",
    stream_url: str = "https://stream.example.com/live.mp3",
    **kwargs,
) -> RadioStation:
    return RadioStation.create(uuid=uuid, name=name, stream_url=stream_url, **kwargs)


class TestStation(unittest.TestCase):
    def test_valid_stream_urls(self) -> None:
        self.assertTrue(is_safe_stream_url("https://stream.example.com/live.mp3"))
        self.assertTrue(is_safe_stream_url("http://radio.example.org:8000/stream?id=1"))
        self.assertTrue(is_safe_stream_url("  https://icecast.example.net/mount  "))

    def test_invalid_stream_urls(self) -> None:
        for bad in (
            "",
            "   ",
            "-https://example.com/stream",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ftp://example.com/live.mp3",
            "https://example.com/has space.mp3",
            "https://example.com/line\nbreak",
            "https:///no-host",
            "https://" + "a" * 2050 + ".example.com",
        ):
            self.assertFalse(is_safe_stream_url(bad), f"Expected unsafe: {bad!r}")

    def test_sanitize_text(self) -> None:
        self.assertEqual(sanitize_text("  Hello\x00\tWorld\n\x7f!  "), "Hello World !")
        self.assertEqual(sanitize_text(12345), "")
        self.assertEqual(len(sanitize_text("x" * 300, max_len=50)), 50)

    def test_country_aliases(self) -> None:
        self.assertEqual(clean_country("The United States of America"), "United States")
        self.assertEqual(clean_country("USA"), "United States")
        self.assertEqual(clean_country("UK"), "United Kingdom")
        self.assertEqual(clean_country("The Russian Federation"), "Russia")
        self.assertEqual(clean_country("Czech Republic"), "Czechia")
        self.assertEqual(clean_country("Viet Nam"), "Vietnam")
        self.assertEqual(clean_country("Germany"), "Germany")

    def test_exact_geo_and_null_island_rejection(self) -> None:
        st_exact = _make_station(country_code="DE", lat=52.52, lon=13.405)
        self.assertTrue(st_exact.has_geo)
        self.assertFalse(st_exact.estimated_geo)
        self.assertAlmostEqual(st_exact.lat, 52.52)
        self.assertAlmostEqual(st_exact.lon, 13.405)

        # Null Island (0, 0) must fall back to estimated country centroid
        st_null = _make_station(uuid="null-de", country_code="DE", lat=0.0, lon=0.0)
        self.assertTrue(st_null.has_geo)
        self.assertTrue(st_null.estimated_geo)
        de_lat, de_lon = COUNTRY_CENTROIDS["DE"]
        self.assertLess(abs(st_null.lat - de_lat), 2.5)
        self.assertLess(abs(st_null.lon - de_lon), 2.5)

        # Invalid geo without known country_code yields no geo
        st_bad = _make_station(country_code="ZZ", lat=float("nan"), lon=200.0)
        self.assertFalse(st_bad.has_geo)
        self.assertIsNone(st_bad.lat)
        self.assertIsNone(st_bad.lon)

    def test_estimated_centroid_fallback_is_deterministic(self) -> None:
        a = _make_station(uuid="same-id", country_code="FR", lat=None, lon=None)
        b = _make_station(uuid="same-id", country_code="FR", lat=None, lon=None)
        c = _make_station(uuid="other-id", country_code="FR", lat=None, lon=None)
        self.assertTrue(a.estimated_geo and b.estimated_geo)
        self.assertEqual((a.lat, a.lon), (b.lat, b.lon))
        self.assertNotEqual((a.lat, a.lon), (c.lat, c.lon))

    def test_from_api_dict_and_custom_name(self) -> None:
        raw = {
            "stationuuid": "abc-123",
            "name": "FIP Paris",
            "url_resolved": "https://icecast.radiofrance.fr/fip-midfi.mp3",
            "homepage": "javascript:alert(1)",
            "tags": "jazz, world, chill",
            "country": "France",
            "countrycode": "fr",
            "state": "Paris",
            "codec": "mp3",
            "bitrate": 128,
            "votes": 500,
            "geo_lat": 48.8566,
            "geo_long": 2.3522,
        }
        st = RadioStation.from_api_dict(raw)
        self.assertIsNotNone(st)
        assert st is not None
        self.assertEqual(st.homepage, "")  # unsafe homepage stripped
        self.assertEqual(st.country_code, "FR")
        self.assertEqual(st.continent, "europe")
        self.assertEqual(st.location_label, "Paris, France")
        self.assertEqual(st.quality_label, "MP3 · 128 kbps")

        renamed = st.with_custom_name("My FIP")
        self.assertEqual(renamed.display_name, "My FIP")
        self.assertIn("my fip", renamed.search_index)

        # Deduplicates identical state and country in location_label
        sg = _make_station(country="Singapore", state="Singapore", country_code="SG")
        self.assertEqual(sg.location_label, "Singapore")

        # Round-trip to_dict -> from_api_dict
        rebuilt = RadioStation.from_api_dict(renamed.to_dict())
        self.assertIsNotNone(rebuilt)
        assert rebuilt is not None
        self.assertEqual(rebuilt.uuid, renamed.uuid)
        self.assertEqual(rebuilt.custom_name, "My FIP")


class TestCategories(unittest.TestCase):
    def test_diacritic_folding(self) -> None:
        self.assertEqual(normalize_search_text("München Straße"), "munchen strasse")
        self.assertEqual(normalize_search_text("Łódź & São Paulo"), "lodz & sao paulo")
        self.assertEqual(normalize_search_text("Música Clásica"), "musica clasica")
        self.assertEqual(normalize_search_text("Aktualités Françaises"), "aktualites francaises")

    def test_bitmask_matching(self) -> None:
        jazz_bit = CATEGORY_BY_ID["jazz"].bit
        news_bit = CATEGORY_BY_ID["news"].bit
        classical_bit = CATEGORY_BY_ID["classical"].bit
        rock_bit = CATEGORY_BY_ID["rock"].bit

        mask = compute_category_mask(["smooth jazz", "nachrichten"])
        self.assertTrue(mask & jazz_bit)
        self.assertTrue(mask & news_bit)
        self.assertFalse(mask & rock_bit)

        # Diacritic tag matching ("clásica" -> classical)
        mask_es = compute_category_mask(["música clásica"])
        self.assertTrue(mask_es & classical_bit)

    def test_classic_rock_is_not_classical(self) -> None:
        rock_bit = CATEGORY_BY_ID["rock"].bit
        classical_bit = CATEGORY_BY_ID["classical"].bit
        pop_bit = CATEGORY_BY_ID["pop"].bit

        mask_cr = compute_category_mask(["classic rock"], name="Classic Rock 101")
        self.assertTrue(mask_cr & rock_bit)
        self.assertFalse(mask_cr & classical_bit)

        mask_ch = compute_category_mask(["classic hits"], name="Classic Hits Radio")
        self.assertTrue(mask_ch & pop_bit)
        self.assertFalse(mask_ch & classical_bit)

        mask_cp = compute_category_mask(["classic pop"])
        self.assertTrue(mask_cp & pop_bit)
        self.assertFalse(mask_cp & classical_bit)

        # Plain "classic" tag without rock/hits/pop does match classical
        mask_cl = compute_category_mask(["classic"])
        self.assertTrue(mask_cl & classical_bit)

    def test_category_from_id_fallback(self) -> None:
        self.assertEqual(category_from_id("jazz").id, "jazz")
        self.assertEqual(category_from_id("unknown-cat").id, "all")
        self.assertEqual(category_from_id(None).id, "all")


class TestContinents(unittest.TestCase):
    def test_iso_codes(self) -> None:
        self.assertEqual(continent_for_station("DE", 51.0, 10.0), "europe")
        self.assertEqual(continent_for_station("US", 40.0, -74.0), "north_america")
        self.assertEqual(continent_for_station("BR", -22.9, -43.2), "south_america")
        self.assertEqual(continent_for_station("JP", 35.6, 139.7), "asia")
        self.assertEqual(continent_for_station("ZA", -33.9, 18.4), "africa")
        self.assertEqual(continent_for_station("AU", -33.8, 151.2), "oceania")
        self.assertEqual(continent_for_station("NZ", -41.3, 174.8), "oceania")
        self.assertEqual(continent_for_station("FJ", -18.1, 178.4), "oceania")

    def test_russia_ural_split(self) -> None:
        # Moscow (37.6E <= 60E) -> Europe
        self.assertEqual(continent_for_station("RU", 55.75, 37.62), "europe")
        # Boundary exactly 60.0E -> Europe
        self.assertEqual(continent_for_station("RU", 56.8, 60.0), "europe")
        # Novosibirsk / Vladivostok (> 60E) -> Asia
        self.assertEqual(continent_for_station("RU", 55.0, 82.9), "asia")
        self.assertEqual(continent_for_station("RU", 43.1, 131.9), "asia")
        # No coordinates -> Europe default from ISO table
        self.assertEqual(continent_for_station("RU", None, None), "europe")

    def test_coordinate_fallback_and_oceania(self) -> None:
        # Unknown country code falls back to coordinates
        self.assertEqual(continent_for_station("", -25.0, 135.0), "oceania")
        self.assertEqual(continent_for_station("", -17.7, -149.4), "oceania")  # Tahiti
        self.assertEqual(continent_for_station("", 48.0, 11.0), "europe")
        self.assertEqual(continent_for_station("", -5.0, 20.0), "africa")
        self.assertEqual(continent_for_station("", 35.0, -100.0), "north_america")
        self.assertEqual(continent_for_station("", -15.0, -60.0), "south_america")
        self.assertEqual(continent_for_station("", 30.0, 105.0), "asia")
        self.assertEqual(continent_for_station("", None, None), "world")

    def test_oceania_view_preset_and_estimated_coords(self) -> None:
        oc = view_from_id("oceania")
        self.assertEqual(oc.id, "oceania")
        self.assertAlmostEqual(oc.center_lon, 158.0)
        self.assertEqual(view_from_id("missing").id, "atlas")

        coords = estimated_coords_for_country("AU", "seed-1")
        self.assertIsNotNone(coords)
        assert coords is not None
        self.assertTrue(-80.0 <= coords[0] <= 80.0)
        self.assertTrue(-180.0 <= coords[1] <= 180.0)
        self.assertIsNone(estimated_coords_for_country("XX", "seed-1"))


class TestFilterEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.stations = [
            _make_station(
                uuid="s1",
                name="München Jazz",
                stream_url="https://example.com/1.mp3",
                tags=["jazz", "swing"],
                country="Germany",
                country_code="DE",
                state="Munich",
                votes=200,
                lat=48.13,
                lon=11.58,
            ),
            _make_station(
                uuid="s2",
                name="Tokyo Techno",
                stream_url="https://example.com/2.mp3",
                tags=["techno", "electronic"],
                country="Japan",
                country_code="JP",
                state="Tokyo",
                votes=500,
                lat=35.68,
                lon=139.76,
            ),
            _make_station(
                uuid="s3",
                name="Berlin Classic Rock",
                stream_url="https://example.com/3.mp3",
                tags=["classic rock"],
                country="Germany",
                country_code="DE",
                state="Berlin",
                votes=300,
                lat=52.52,
                lon=13.40,
            ),
        ]

    def test_filter_by_category_continent_and_query(self) -> None:
        self.assertEqual(len(filter_stations(self.stations)), 3)
        self.assertEqual(
            [s.uuid for s in filter_stations(self.stations, continent_id="europe")],
            ["s1", "s3"],
        )
        self.assertEqual(
            [s.uuid for s in filter_stations(self.stations, category_id="electronic")],
            ["s2"],
        )
        self.assertEqual(
            [s.uuid for s in filter_stations(self.stations, query="munchen jazz")],
            ["s1"],
        )
        self.assertEqual(
            filter_stations(self.stations, category_id="classical", query="berlin"),
            [],
        )

    def test_merge_stations_deduplicates_and_sorts(self) -> None:
        dup_uuid = _make_station(
            uuid="s1", name="Dup UUID", stream_url="https://example.com/new.mp3", votes=9999
        )
        dup_url = _make_station(
            uuid="s9", name="Dup URL", stream_url="https://example.com/2.mp3", votes=9999
        )
        extra = _make_station(
            uuid="s4", name="New Top", stream_url="https://example.com/4.mp3", votes=1000
        )
        merged = merge_stations(self.stations, [dup_uuid, dup_url, extra])
        self.assertEqual([s.uuid for s in merged], ["s4", "s2", "s3", "s1"])

    def test_filter_hd_only_and_exact_geo_only(self) -> None:
        hd_exact = _make_station(
            uuid="hd-exact",
            name="HD Exact",
            stream_url="https://example.com/hd.mp3",
            bitrate=128,
            country_code="DE",
            lat=52.52,
            lon=13.40,
        )
        hd_high = _make_station(
            uuid="hd-320",
            name="HD 320 Est",
            stream_url="https://example.com/hd320.mp3",
            bitrate=320,
            country_code="FR",
            lat=None,
            lon=None,
        )
        sd_exact = _make_station(
            uuid="sd-96",
            name="SD 96 Exact",
            stream_url="https://example.com/sd96.mp3",
            bitrate=96,
            country_code="DE",
            lat=48.13,
            lon=11.58,
        )
        no_geo = _make_station(
            uuid="no-geo",
            name="No Geo HD",
            stream_url="https://example.com/nogeo.mp3",
            bitrate=192,
            country_code="",
            lat=None,
            lon=None,
        )
        pool = [hd_exact, hd_high, sd_exact, no_geo]

        self.assertEqual(
            [s.uuid for s in filter_stations(pool, hd_only=True)],
            ["hd-exact", "hd-320", "no-geo"],
        )
        self.assertEqual(
            [s.uuid for s in filter_stations(pool, exact_geo_only=True)],
            ["hd-exact", "sd-96"],
        )
        self.assertEqual(
            [s.uuid for s in filter_stations(pool, hd_only=True, exact_geo_only=True)],
            ["hd-exact"],
        )

    def test_sort_stations_modes(self) -> None:
        berlin = _make_station(
            uuid="ber",
            name="Zeta Berlin",
            stream_url="https://example.com/ber.mp3",
            bitrate=128,
            votes=100,
            lat=52.52,
            lon=13.405,
        )
        paris = _make_station(
            uuid="par",
            name="Alpha Paris",
            stream_url="https://example.com/par.mp3",
            bitrate=320,
            votes=300,
            lat=48.8566,
            lon=2.3522,
        )
        tokyo = _make_station(
            uuid="tok",
            name="Mid Tokyo",
            stream_url="https://example.com/tok.mp3",
            bitrate=64,
            votes=500,
            lat=35.6762,
            lon=139.6503,
        )
        nogeo = _make_station(
            uuid="nogeo",
            name="Beta NoGeo",
            stream_url="https://example.com/ng.mp3",
            bitrate=256,
            votes=50,
            country_code="",
            lat=None,
            lon=None,
        )
        pool = [berlin, paris, tokyo, nogeo]

        self.assertEqual(
            [s.uuid for s in sort_stations(pool, sort_by="popular")],
            ["tok", "par", "ber", "nogeo"],
        )
        self.assertEqual(
            [s.uuid for s in sort_stations(pool, sort_by="bitrate")],
            ["par", "nogeo", "ber", "tok"],
        )
        self.assertEqual(
            [s.uuid for s in sort_stations(pool, sort_by="name")],
            ["par", "nogeo", "tok", "ber"],
        )
        # Nearest to Berlin: Berlin -> Paris -> Tokyo -> geo-less last
        self.assertEqual(
            [s.uuid for s in sort_stations(pool, sort_by="nearest", center_lat=52.52, center_lon=13.405)],
            ["ber", "par", "tok", "nogeo"],
        )
        # Nearest without coordinates falls back to popular
        self.assertEqual(
            [s.uuid for s in sort_stations(pool, sort_by="nearest")],
            ["tok", "par", "ber", "nogeo"],
        )


class TestGlobeMath(unittest.TestCase):
    def test_wrap_and_shortest_delta(self) -> None:
        self.assertAlmostEqual(wrap_lon(190.0), -170.0)
        self.assertAlmostEqual(wrap_lon(-190.0), 170.0)
        self.assertAlmostEqual(wrap_lon(180.0), 180.0)
        self.assertAlmostEqual(shortest_lon_delta(170.0, -170.0), 20.0)
        self.assertAlmostEqual(shortest_lon_delta(-170.0, 170.0), -20.0)
        self.assertEqual(clamp_lat(95.0), 82.0)
        self.assertEqual(clamp_lat(-95.0), -82.0)

    def test_mercator_roundtrip(self) -> None:
        for lat, lon in ((0.0, 0.0), (52.52, 13.405), (-33.8688, 151.2093), (64.9, -19.0), (-55.0, 179.5)):
            nx = lon_to_norm_x(lon)
            ny = lat_to_norm_y(lat)
            self.assertTrue(0.0 <= nx <= 1.0)
            self.assertTrue(0.0 <= ny <= 1.0)
            self.assertAlmostEqual(norm_x_to_lon(nx), lon, places=6)
            self.assertAlmostEqual(norm_y_to_lat(ny), lat, places=6)

    def test_globe_project_unproject_roundtrip(self) -> None:
        cam = GlobeCamera(center_lat=30.0, center_lon=10.0, zoom=1.2)
        cx, cy, r = 400.0, 300.0, 200.0
        for lat, lon in ((30.0, 10.0), (51.5, -0.1), (40.7, 25.0), (0.0, 0.0)):
            proj = cam.project(lat, lon, cx, cy, r)
            self.assertIsNotNone(proj)
            assert proj is not None
            sx, sy, depth = proj
            self.assertGreater(depth, 0.02)
            unp = cam.unproject(sx, sy, cx, cy, r)
            self.assertIsNotNone(unp)
            assert unp is not None
            self.assertAlmostEqual(unp[0], lat, places=5)
            self.assertAlmostEqual(unp[1], lon, places=5)

        # Antipode is behind the globe -> None
        self.assertIsNone(cam.project(-30.0, -170.0, cx, cy, r))
        # Outside disk -> None
        self.assertIsNone(cam.unproject(cx + r + 10.0, cy, cx, cy, r))

    def test_camera_lerp_crosses_antimeridian_shortest_path(self) -> None:
        a = GlobeCamera(center_lat=-20.0, center_lon=170.0, zoom=1.0)
        b = GlobeCamera(center_lat=-10.0, center_lon=-170.0, zoom=2.0)
        mid = GlobeCamera.lerp(a, b, 0.5)
        self.assertAlmostEqual(mid.center_lat, -15.0, places=5)
        self.assertAlmostEqual(abs(mid.center_lon), 180.0, places=5)
        self.assertAlmostEqual(mid.zoom, 1.5, places=5)

    def test_clustering(self) -> None:
        self.assertEqual(globe_zoom_tier(1.0), 0)
        self.assertEqual(globe_zoom_tier(5.5), 4)

        # Two nearby stations in Berlin should merge into one cluster, primary = highest votes
        st_a = _make_station(uuid="a", name="Low", lat=52.52, lon=13.40, votes=10)
        st_b = _make_station(uuid="b", name="High", lat=52.53, lon=13.41, votes=500)
        st_far = _make_station(uuid="c", name="Tokyo", lat=35.68, lon=139.76, votes=100)
        st_nogeo = _make_station(uuid="d", name="NoGeo", lat=None, lon=None, country_code="")

        clusters = cluster_for_globe([st_a, st_b, st_far, st_nogeo], zoom=1.0)
        self.assertEqual(len(clusters), 2)
        # Sorted by count ascending (size 1 before size 2)
        self.assertEqual(clusters[0].count, 1)
        self.assertEqual(clusters[0].primary.uuid, "c")
        self.assertEqual(clusters[1].count, 2)
        self.assertEqual(clusters[1].primary.uuid, "b")

        # High OSM zoom splits close stations into separate clusters
        osm_clusters = cluster_for_osm([st_a, st_b], zoom=12.0)
        self.assertEqual(len(osm_clusters), 2)

        # Direct cell cluster test
        direct = cluster_stations_by_cell([st_a, st_b], 1.0)
        self.assertEqual(len(direct), 1)
        self.assertAlmostEqual(direct[0].lat, 52.525, places=2)

    def test_subsolar_point_and_vector(self) -> None:
        june_solstice = datetime.datetime(2026, 6, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        dec_solstice = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        mar_equinox = datetime.datetime(2026, 3, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
        sep_equinox = datetime.datetime(2026, 9, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)
        midnight = datetime.datetime(2026, 6, 21, 0, 0, 0, tzinfo=datetime.timezone.utc)

        lat_jun, lon_jun = subsolar_point(june_solstice)
        self.assertTrue(22.5 <= lat_jun <= 24.0, f"Unexpected June declination: {lat_jun}")
        self.assertTrue(-5.0 <= lon_jun <= 5.0, f"Unexpected noon longitude: {lon_jun}")

        lat_dec, lon_dec = subsolar_point(dec_solstice)
        self.assertTrue(-24.0 <= lat_dec <= -22.5, f"Unexpected Dec declination: {lat_dec}")
        self.assertTrue(-5.0 <= lon_dec <= 5.0, f"Unexpected noon longitude: {lon_dec}")

        for eq in (mar_equinox, sep_equinox):
            lat_eq, lon_eq = subsolar_point(eq)
            self.assertLess(abs(lat_eq), 1.5, f"Equinox declination too large: {lat_eq}")
            self.assertTrue(-180.0 <= lon_eq <= 180.0)

        _, lon_mid = subsolar_point(midnight)
        self.assertTrue(-180.0 <= lon_mid <= 180.0)
        self.assertGreater(abs(lon_mid), 175.0)

        # Naive datetime treated as UTC matches aware UTC datetime
        naive = datetime.datetime(2026, 6, 21, 12, 0, 0)
        self.assertEqual(subsolar_point(naive), (lat_jun, lon_jun))

        # Unit vector check across times
        for dt in (june_solstice, dec_solstice, mar_equinox, midnight):
            vx, vy, vz = subsolar_vector(dt)
            norm = math.sqrt(vx * vx + vy * vy + vz * vz)
            self.assertAlmostEqual(norm, 1.0, places=9)

    def test_haversine_km(self) -> None:
        # Zero self-distance
        self.assertAlmostEqual(haversine_km(52.52, 13.405, 52.52, 13.405), 0.0, places=9)
        # Berlin <-> Tokyo (~8918 km)
        d_bt = haversine_km(52.5200, 13.4050, 35.6762, 139.6503)
        d_tb = haversine_km(35.6762, 139.6503, 52.5200, 13.4050)
        self.assertAlmostEqual(d_bt, d_tb, places=6)
        self.assertTrue(8850.0 < d_bt < 9000.0, f"Unexpected Berlin-Tokyo distance: {d_bt}")
        # 1 degree along equator (~111.19 km)
        d_eq = haversine_km(0.0, 0.0, 0.0, 1.0)
        self.assertTrue(110.5 < d_eq < 112.0, f"Unexpected 1-deg equator distance: {d_eq}")


class TestStores(unittest.TestCase):
    def test_favorites_store_slots_reorder_rename_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "favorites.json"
            store = FavoritesStore(path=path)
            self.assertEqual(store.items, [])

            stations = [
                _make_station(uuid=f"u{i}", name=f"Station {i}", stream_url=f"https://ex.com/{i}")
                for i in range(1, 11)
            ]
            for st in stations:
                self.assertTrue(store.toggle(st))

            self.assertEqual(len(store.items), 10)
            self.assertEqual(store.slot(1).uuid, "u1")  # type: ignore[union-attr]
            self.assertEqual(store.slot(9).uuid, "u9")  # type: ignore[union-attr]
            self.assertIsNone(store.slot(0))
            self.assertIsNone(store.slot(100))

            # Reorder slot 0 -> 2
            self.assertTrue(store.move(0, 2))
            self.assertEqual([s.uuid for s in store.items[:3]], ["u2", "u3", "u1"])
            self.assertFalse(store.move(0, 0))
            self.assertFalse(store.move(-1, 2))

            # Rename
            self.assertTrue(store.rename("u2", "My Morning Jazz"))
            self.assertEqual(store.slot(1).display_name, "My Morning Jazz")  # type: ignore[union-attr]
            self.assertFalse(store.rename("missing", "Nope"))

            # Reload from disk preserves order & nickname
            reloaded = FavoritesStore(path=path)
            self.assertEqual([s.uuid for s in reloaded.items[:3]], ["u2", "u3", "u1"])
            self.assertEqual(reloaded.slot(1).display_name, "My Morning Jazz")  # type: ignore[union-attr]

            # Remove & re-insert at original index (undo flow)
            removed = reloaded.remove("u3")
            self.assertIsNotNone(removed)
            assert removed is not None
            self.assertEqual(removed[0], 1)
            self.assertFalse(reloaded.is_favorite("u3"))
            reloaded.add(removed[1], index=removed[0])
            self.assertEqual([s.uuid for s in reloaded.items[:3]], ["u2", "u3", "u1"])

            # Toggle removes existing
            self.assertFalse(reloaded.toggle(stations[0]))
            self.assertFalse(reloaded.is_favorite("u1"))

    def test_settings_store_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            # Write out-of-range and invalid fields
            path.write_text(
                json.dumps(
                    {
                        "skin": "../evil",
                        "volume": 999,
                        "window_size": [100, 99999],
                        "show_borders": "not-a-bool",
                        "auto_rotate": False,
                        "language": "de",
                        "left_width": 99999,
                        "right_width": "wide",
                    }
                ),
                encoding="utf-8",
            )
            store = SettingsStore(path=path)
            self.assertEqual(store.get("skin"), DEFAULT_SETTINGS["skin"])
            self.assertEqual(store.get("volume"), 100)
            self.assertEqual(store.get("window_size"), [560, 2160])
            self.assertTrue(store.get("show_borders"))
            self.assertFalse(store.get("auto_rotate"))
            self.assertEqual(store.get("language"), "de")
            self.assertEqual(store.get("left_width"), 3840)
            self.assertEqual(store.get("right_width"), 0)

            store.set("skin", "satellite")
            store.update({"volume": 42, "muted": True, "left_width": 300, "right_width": 410})
            reloaded = SettingsStore(path=path)
            self.assertEqual(reloaded.get("left_width"), 300)
            self.assertEqual(reloaded.get("right_width"), 410)
            self.assertEqual(reloaded.get("skin"), "satellite")
            self.assertEqual(reloaded.get("volume"), 42)
            self.assertTrue(reloaded.get("muted"))

    def test_last_station_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "last_station.json"
            store = LastStationStore(path=path)
            self.assertIsNone(store.load())

            st = _make_station(uuid="last-1", name="FIP", country_code="FR", lat=48.85, lon=2.35)
            store.save(st)
            loaded = store.load()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.uuid, "last-1")
            self.assertEqual(loaded.name, "FIP")

            # Hostile URL in file must be rejected on load
            path.write_text(json.dumps({"uuid": "bad", "name": "Bad", "url": "file:///etc/passwd"}), encoding="utf-8")
            self.assertIsNone(store.load())

    def test_history_store_records_updates_and_caps(self) -> None:
        from radio.stores import HistoryStore

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "history.json"
            store = HistoryStore(path=path, max_items=3)
            self.assertEqual(store.items, [])

            s1 = _make_station(uuid="h-1", name="Station One", country_code="DE", lat=52.5, lon=13.4)
            s2 = _make_station(uuid="h-2", name="Station Two", country_code="FR", lat=48.8, lon=2.3)
            s3 = _make_station(uuid="h-3", name="Station Three", country_code="JP", lat=35.6, lon=139.7)
            s4 = _make_station(uuid="h-4", name="Station Four", country_code="US", lat=40.7, lon=-74.0)

            store.record(s1)
            store.update_track("h-1", "Artist A – Song 1")
            store.record(s2)
            store.record(s3)
            # Re-playing s1 bumps it to top and keeps its last_title
            store.record(s1)
            self.assertEqual([e.station.uuid for e in store.items], ["h-1", "h-3", "h-2"])
            self.assertEqual(store.items[0].last_title, "Artist A – Song 1")

            # Adding 4th trims oldest (h-2)
            store.record(s4)
            self.assertEqual([e.station.uuid for e in store.items], ["h-4", "h-1", "h-3"])

            # Rename propagates and persists
            self.assertTrue(store.rename_station("h-1", "My One"))
            reloaded = HistoryStore(path=path, max_items=3)
            self.assertEqual([e.station.uuid for e in reloaded.items], ["h-4", "h-1", "h-3"])
            self.assertEqual(reloaded.items[1].station.display_name, "My One")

            reloaded.clear()
            self.assertEqual(reloaded.items, [])

    def test_mpv_player_stops_on_unsafe_url_and_max_reconnects(self) -> None:
        from radio.mpv_player import MpvPlayer

        player = MpvPlayer()
        sent: list[list] = []
        player._send_cmd_locked = lambda cmd: (sent.append(cmd), True)[1]  # type: ignore[method-assign]

        # B2: Unsafe URL stops previous playback instead of leaving old audio running
        player._want_playing = True
        player._status = "playing"
        bad = RadioStation(
            uuid="bad-1",
            name="Bad",
            stream_url="http://127.0.0.1:8000/stream",
            homepage="",
            country="Test",
            country_code="DE",
            state="",
            tags=(),
            codec="MP3",
            bitrate=128,
            votes=1,
            click_count=1,
            lat=52.5,
            lon=13.4,
            continent="europe",
            estimated_geo=False,
        )
        player.play(bad)
        self.assertIn(["stop"], sent)
        self.assertEqual(player.snapshot().status, "error")
        self.assertFalse(player._want_playing)

        # B3: Exhausting reconnects sends stop so a slow stream cannot wake up behind error
        sent.clear()
        player._want_playing = True
        player._station = _make_station(uuid="ok-1", name="OK", country_code="DE", lat=52.5, lon=13.4)
        player._reconnect_attempts = 3
        player._schedule_reconnect_locked(player._generation, reason="Connection timed out")
        self.assertIn(["stop"], sent)
        self.assertEqual(player.snapshot().status, "error")
        self.assertEqual(player.snapshot().error_message, "Connection timed out")

        # media-title updates on subsequent songs when no ICY metadata arrived
        player._has_icy_metadata = False
        player._stream_title = ""
        player._handle_ipc_line(json.dumps({"event": "property-change", "name": "media-title", "data": "Song One"}).encode())
        self.assertEqual(player.snapshot().stream_title, "Song One")
        player._handle_ipc_line(json.dumps({"event": "property-change", "name": "media-title", "data": "Song Two"}).encode())
        self.assertEqual(player.snapshot().stream_title, "Song Two")

        # HiDPI base enabled on dark and light skins
        from radio.map_skins import SKIN_BY_ID
        self.assertTrue(SKIN_BY_ID["dark"].hidpi_base)
        self.assertTrue(SKIN_BY_ID["light"].hidpi_base)

    def test_favorites_store_groups_and_import_stations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "favorites.json"
            store = FavoritesStore(path=path)
            s1 = _make_station(uuid="g1", name="Focus FM", stream_url="https://ex.com/focus.mp3")
            s2 = _make_station(uuid="g2", name="Jazz Club", stream_url="https://ex.com/jazz.mp3")
            s3 = _make_station(uuid="g3", name="Morning News", stream_url="https://ex.com/news.mp3")
            store.add(s1)
            store.add(s2)
            store.add(s3)

            self.assertEqual(store.groups, [])
            self.assertTrue(store.set_group("g1", "Focus"))
            self.assertTrue(store.set_group("g2", "Chill"))
            self.assertTrue(store.set_group("g3", "Focus"))
            self.assertFalse(store.set_group("unknown", "Nope"))
            self.assertEqual(store.groups, ["Focus", "Chill"])

            # Persistence across reload
            reloaded = FavoritesStore(path=path)
            self.assertEqual(reloaded.groups, ["Focus", "Chill"])
            self.assertEqual(reloaded.get("g1").group, "Focus")  # type: ignore[union-attr]

            # Clearing group removes it from unique groups when unused
            self.assertTrue(reloaded.set_group("g2", ""))
            self.assertEqual(reloaded.groups, ["Focus"])

            # Rename existing entry to verify import_stations preserves it
            reloaded.rename("g1", "My Focus")

            # import_stations deduplicates by uuid and stream_url, preserves existing
            incoming = [
                _make_station(uuid="g1", name="Overwrite Attempt", stream_url="https://ex.com/other.mp3"),
                _make_station(uuid="g-dup-url", name="Same URL", stream_url="https://ex.com/jazz.mp3"),
                _make_station(uuid="g4", name="Fresh One", stream_url="https://ex.com/fresh.mp3", group="Drive"),
                _make_station(uuid="g4", name="Dup In Batch", stream_url="https://ex.com/fresh2.mp3"),
                _make_station(uuid="g5", name="Dup URL In Batch", stream_url="https://ex.com/fresh.mp3"),
            ]
            added = reloaded.import_stations(incoming)
            self.assertEqual(added, 1)
            self.assertEqual([s.uuid for s in reloaded.items], ["g1", "g2", "g3", "g4"])
            self.assertEqual(reloaded.get("g1").display_name, "My Focus")  # type: ignore[union-attr]
            self.assertEqual(reloaded.groups, ["Focus", "Drive"])

    def test_song_log_store_dedup_cap_persistence_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "songs.json"
            store = SongLogStore(path=path)
            self.assertEqual(store.items, [])

            s1 = _make_station(uuid="sl-1", name="FIP", stream_url="https://ex.com/fip.mp3")
            s2 = _make_station(uuid="sl-2", name="KEXP", stream_url="https://ex.com/kexp.mp3")

            # Empty title or identical to station name is ignored
            self.assertFalse(store.record(s1, "   "))
            self.assertFalse(store.record(s1, "fip"))

            # Record new songs & dedup consecutive identical titles on same station
            self.assertTrue(store.record(s1, "Miles Davis - So What"))
            self.assertFalse(store.record(s1, "Miles Davis - So What"))
            # Same song on a different station is allowed
            self.assertTrue(store.record(s2, "Miles Davis - So What"))
            self.assertTrue(store.record(s1, "Radiohead - Reckoner"))
            # Earlier identical song+station bumps to top without duplicating
            self.assertTrue(store.record(s1, "Miles Davis - So What"))
            self.assertEqual(
                [(e.title, e.station_uuid) for e in store.items],
                [
                    ("Miles Davis - So What", "sl-1"),
                    ("Radiohead - Reckoner", "sl-1"),
                    ("Miles Davis - So What", "sl-2"),
                ],
            )

            # Cap at default 200 entries
            for i in range(MAX_SONG_LOG_ITEMS + 15):
                store.record(s1, f"Track #{i}")
            self.assertEqual(len(store.items), MAX_SONG_LOG_ITEMS)
            self.assertEqual(store.items[0].title, f"Track #{MAX_SONG_LOG_ITEMS + 14}")

            # Reload from disk preserves entries and cap
            reloaded = SongLogStore(path=path)
            self.assertEqual(len(reloaded.items), MAX_SONG_LOG_ITEMS)
            self.assertEqual(reloaded.items[0].title, f"Track #{MAX_SONG_LOG_ITEMS + 14}")

            # Clear empties and persists
            reloaded.clear()
            self.assertEqual(reloaded.items, [])
            self.assertEqual(SongLogStore(path=path).items, [])


class TestPlaylistIO(unittest.TestCase):
    def test_create_custom_station_validation(self) -> None:
        st = create_custom_station(
            name="  My Indie FM  ",
            stream_url="https://radio.example.org/indie.aac",
            homepage="javascript:alert(1)",
            country="Germany",
            country_code="DE",
            group="Work",
        )
        self.assertIsNotNone(st)
        assert st is not None
        self.assertTrue(st.uuid.startswith("custom-"))
        self.assertEqual(st.name, "My Indie FM")
        self.assertEqual(st.homepage, "")  # unsafe homepage stripped
        self.assertEqual(st.group, "Work")

        for bad_url in (
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://127.0.0.1:8000/stream.mp3",
            "http://localhost/stream.mp3",
            "http://192.168.1.5/live.mp3",
            "ftp://radio.example.org/live.mp3",
        ):
            self.assertIsNone(
                create_custom_station(name="Bad", stream_url=bad_url),
                f"Expected rejection for {bad_url!r}",
            )

    def test_parse_m3u_and_pls(self) -> None:
        m3u = (
            "#EXTM3U\n"
            "#EXTINF:-1,Jazz 24\n"
            "https://stream.example.org/jazz.mp3\n"
            "#EXTINF:-1,Duplicate URL\n"
            "https://stream.example.org/jazz.mp3\n"
            "#EXTINF:-1,Evil Local\n"
            "http://127.0.0.1/evil.mp3\n"
            "https://stream.example.org/unnamed.aac\n"
        )
        parsed_m3u = parse_m3u(m3u)
        self.assertEqual(len(parsed_m3u), 2)
        self.assertEqual(parsed_m3u[0].name, "Jazz 24")
        self.assertEqual(parsed_m3u[0].stream_url, "https://stream.example.org/jazz.mp3")
        self.assertEqual(parsed_m3u[1].name, "https://stream.example.org/unnamed.aac")

        pls = (
            "[playlist]\n"
            "NumberOfEntries=4\n"
            "File10=https://stream.example.org/ten.mp3\n"
            "Title10=Station Ten\n"
            "File1=https://stream.example.org/one.mp3\n"
            "Title1=Station One\n"
            "File2=file:///etc/shadow\n"
            "Title2=Blocked\n"
            "File3=https://stream.example.org/one.mp3\n"
            "Title3=Dup One\n"
        )
        parsed_pls = parse_pls(pls)
        self.assertEqual([s.name for s in parsed_pls], ["Station One", "Station Ten"])
        self.assertEqual(
            [s.stream_url for s in parsed_pls],
            ["https://stream.example.org/one.mp3", "https://stream.example.org/ten.mp3"],
        )

    def test_parse_json_favorites_snake_and_camel_case(self) -> None:
        payload = {
            "favorites": [
                {
                    "uuid": "snake-1",
                    "name": "Snake FM",
                    "url_resolved": "https://stream.example.org/snake.mp3",
                    "country_code": "de",
                    "click_count": 42,
                    "custom_name": "My Snake",
                    "estimated_geo": False,
                    "geo_lat": 52.52,
                    "geo_long": 13.40,
                    "group": "Focus",
                },
                {
                    "uuid": "camel-1",
                    "name": "Camel FM",
                    "streamUrl": "https://stream.example.org/camel.aac",
                    "countryCode": "fr",
                    "clickCount": 99,
                    "customName": "My Camel",
                    "estimatedGeo": True,
                    "lat": 48.85,
                    "lon": 2.35,
                },
                {
                    "uuid": "bad-local",
                    "name": "Localhost",
                    "streamUrl": "http://127.0.0.1/live",
                },
            ]
        }
        parsed = parse_json_favorites(json.dumps(payload))
        self.assertEqual(len(parsed), 2)
        s_snake, s_camel = parsed
        self.assertEqual(s_snake.uuid, "snake-1")
        self.assertEqual(s_snake.display_name, "My Snake")
        self.assertEqual(s_snake.country_code, "DE")
        self.assertEqual(s_snake.click_count, 42)
        self.assertEqual(s_snake.group, "Focus")

        self.assertEqual(s_camel.uuid, "camel-1")
        self.assertEqual(s_camel.display_name, "My Camel")
        self.assertEqual(s_camel.country_code, "FR")
        self.assertEqual(s_camel.click_count, 99)
        self.assertTrue(s_camel.estimated_geo)

        self.assertEqual(parse_json_favorites("{not json"), [])

    def test_import_rejects_symlinks_and_export_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            stations = [
                _make_station(
                    uuid="rt-1",
                    name="FIP Paris",
                    stream_url="https://stream.example.org/fip.mp3",
                    country="France",
                    country_code="FR",
                    bitrate=192,
                    lat=48.8566,
                    lon=2.3522,
                    custom_name="FIP Live",
                    group="Favorites",
                ),
                _make_station(
                    uuid="rt-2",
                    name="KEXP Seattle",
                    stream_url="https://stream.example.org/kexp.aac",
                    country="United States",
                    country_code="US",
                    bitrate=128,
                    lat=47.6062,
                    lon=-122.3321,
                ),
            ]

            # M3U export + round-trip
            m3u_path = base / "favs.m3u"
            export_m3u_file(m3u_path, stations)
            reimported_m3u = import_playlist_file(m3u_path)
            self.assertEqual(len(reimported_m3u), 2)
            self.assertEqual([s.name for s in reimported_m3u], ["FIP Live", "KEXP Seattle"])
            self.assertEqual([s.stream_url for s in reimported_m3u], [s.stream_url for s in stations])

            # JSON export + round-trip
            json_path = base / "favs.json"
            export_json_file(json_path, stations)
            reimported_json = import_playlist_file(json_path)
            self.assertEqual(len(reimported_json), 2)
            self.assertEqual(reimported_json[0].uuid, "rt-1")
            self.assertEqual(reimported_json[0].display_name, "FIP Live")
            self.assertEqual(reimported_json[0].group, "Favorites")
            self.assertEqual(reimported_json[1].bitrate, 128)

            # Symlink must be rejected via O_NOFOLLOW
            link_path = base / "symlink.json"
            os.symlink(json_path, link_path)
            self.assertEqual(import_playlist_file(link_path), [])

    def test_export_songs_csv_neutralizes_formula_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "songs.csv"
            entries = [
                SongLogEntry(title="=HYPERLINK(\"http://evil\")", station_name="+cmd|' /C calc'!A0", station_uuid="u1", heard_at=1700000000),
                SongLogEntry(title="-2+3", station_name="@SUM(A1:A2)", station_uuid="u2", heard_at=0),
                SongLogEntry(title="Normal Artist - Normal Song", station_name="FIP", station_uuid="u3", heard_at=1700000060),
            ]
            export_songs_csv(csv_path, entries)
            with csv_path.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))

            self.assertEqual(rows[0], ["Time (UTC)", "Song", "Station"])
            self.assertEqual(rows[1][0], "2023-11-14 22:13:20")
            self.assertTrue(rows[1][1].startswith("'="))
            self.assertTrue(rows[1][2].startswith("'+"))
            self.assertEqual(rows[2][0], "")
            self.assertTrue(rows[2][1].startswith("'-"))
            self.assertTrue(rows[2][2].startswith("'@"))
            self.assertEqual(rows[3][1], "Normal Artist - Normal Song")
            self.assertEqual(rows[3][2], "FIP")

    def test_lookup_song_url_allowlist(self) -> None:
        self.assertEqual(
            lookup_song_url("musicbrainz", "Daft Punk - Harder Better"),
            "https://musicbrainz.org/search?type=recording&query=Daft%20Punk%20-%20Harder%20Better",
        )
        self.assertEqual(
            lookup_song_url("youtube_music", "A & B"),
            "https://music.youtube.com/search?q=A%20%26%20B",
        )
        self.assertEqual(
            lookup_song_url("spotify", "Miles Davis"),
            "https://open.spotify.com/search/Miles%20Davis",
        )
        # Reject unknown providers and blank queries
        self.assertEqual(lookup_song_url("google", "Miles Davis"), "")
        self.assertEqual(lookup_song_url("javascript", "alert(1)"), "")
        self.assertEqual(lookup_song_url("", "Miles Davis"), "")
        self.assertEqual(lookup_song_url("spotify", "   "), "")


class _FakeVariant:
    def __init__(self, sig: str, value) -> None:
        self.sig = sig
        self.value = value

    @classmethod
    def _unpack_val(cls, val):
        if isinstance(val, cls):
            return cls._unpack_val(val.value)
        if isinstance(val, dict):
            return {k: cls._unpack_val(v) for k, v in val.items()}
        if isinstance(val, tuple):
            return tuple(cls._unpack_val(v) for v in val)
        if isinstance(val, list):
            return [cls._unpack_val(v) for v in val]
        return val

    def unpack(self):
        return self._unpack_val(self.value)


class _FakeGLib:
    Variant = _FakeVariant


class TestMpris(unittest.TestCase):
    def _make_service(self) -> tuple[MprisService, list[tuple]]:
        events: list[tuple] = []
        with mock.patch.object(MprisService, "_start", lambda _self: None):
            svc = MprisService(
                on_play=lambda: events.append(("play",)),
                on_pause=lambda: events.append(("pause",)),
                on_play_pause=lambda: events.append(("play_pause",)),
                on_stop=lambda: events.append(("stop",)),
                on_next=lambda: events.append(("next",)),
                on_previous=lambda: events.append(("previous",)),
                on_volume=lambda v: events.append(("volume", v)),
                on_raise=lambda: events.append(("raise",)),
                on_quit=lambda: events.append(("quit",)),
            )
        svc._glib = _FakeGLib
        return svc, events

    def test_playback_status_mapping(self) -> None:
        self.assertEqual(playback_status_to_mpris("playing"), "Playing")
        self.assertEqual(playback_status_to_mpris("connecting"), "Playing")
        self.assertEqual(playback_status_to_mpris("buffering"), "Playing")
        self.assertEqual(playback_status_to_mpris("paused"), "Paused")
        self.assertEqual(playback_status_to_mpris("stopped"), "Stopped")
        self.assertEqual(playback_status_to_mpris("idle"), "Stopped")
        self.assertEqual(playback_status_to_mpris("error"), "Stopped")

    def test_metadata_properties_methods_and_update_signals(self) -> None:
        svc, events = self._make_service()

        # No station -> NoTrack
        empty_meta = svc._build_metadata().unpack()
        self.assertEqual(empty_meta["mpris:trackid"], "/org/mpris/MediaPlayer2/TrackList/NoTrack")
        self.assertEqual(svc._on_get_property(None, None, OBJECT_PATH, IFACE_ROOT, "Identity").unpack(), "Earth Radio Map")
        self.assertEqual(svc._on_get_property(None, None, OBJECT_PATH, IFACE_PLAYER, "PlaybackStatus").unpack(), "Stopped")
        self.assertFalse(svc._on_get_property(None, None, OBJECT_PATH, IFACE_PLAYER, "CanSeek").unpack())

        # Attach mock D-Bus connection to observe PropertiesChanged emissions
        emitted: list[tuple] = []
        fake_conn = mock.Mock()
        fake_conn.emit_signal.side_effect = lambda *args: emitted.append(args)
        svc._conn = fake_conn

        st = _make_station(
            uuid="fip-01/live",
            name="FIP",
            country="France",
            country_code="FR",
            state="Paris",
            custom_name="FIP Jazz",
        )
        # Playing station without stream title
        svc.update(PlaybackSnapshot(status="playing", station=st, stream_title="", volume=80, muted=False))
        self.assertEqual(len(emitted), 1)
        _dest, obj_path, iface, sig_name, payload = emitted[-1]
        self.assertEqual((obj_path, iface, sig_name), (OBJECT_PATH, IFACE_PROPS, "PropertiesChanged"))
        iface_target, changed, _invalidated = payload.unpack()
        self.assertEqual(iface_target, IFACE_PLAYER)
        self.assertEqual(changed["PlaybackStatus"], "Playing")
        self.assertEqual(changed["Metadata"]["mpris:trackid"], "/org/omarchy/earthradiomap/station/fip_01_live")
        self.assertEqual(changed["Metadata"]["xesam:title"], "FIP Jazz")
        self.assertEqual(changed["Metadata"]["xesam:artist"], ["Paris, France"])
        self.assertAlmostEqual(changed["Volume"], 0.8)

        # Updating stream title maps title -> xesam:title, station -> xesam:artist, location -> xesam:album
        svc.update(PlaybackSnapshot(status="playing", station=st, stream_title="Bill Evans - Peace Piece", volume=80, muted=True))
        self.assertEqual(len(emitted), 2)
        _, changed2, _ = emitted[-1][4].unpack()
        self.assertEqual(changed2["Metadata"]["xesam:title"], "Bill Evans - Peace Piece")
        self.assertEqual(changed2["Metadata"]["xesam:artist"], ["FIP Jazz"])
        self.assertEqual(changed2["Metadata"]["xesam:album"], "Paris, France")
        self.assertAlmostEqual(changed2["Volume"], 0.0)
        self.assertAlmostEqual(svc._on_get_property(None, None, OBJECT_PATH, IFACE_PLAYER, "Volume").unpack(), 0.0)

        # Identical snapshot emits no redundant signal
        svc.update(PlaybackSnapshot(status="playing", station=st, stream_title="Bill Evans - Peace Piece", volume=80, muted=True))
        self.assertEqual(len(emitted), 2)

        # Volume setter clamps into 0..100
        self.assertTrue(svc._on_set_property(None, None, OBJECT_PATH, IFACE_PLAYER, "Volume", _FakeVariant("d", 0.65)))
        self.assertTrue(svc._on_set_property(None, None, OBJECT_PATH, IFACE_PLAYER, "Volume", _FakeVariant("d", 1.8)))
        self.assertFalse(svc._on_set_property(None, None, OBJECT_PATH, IFACE_PLAYER, "Unknown", _FakeVariant("d", 0.5)))

        # Method dispatch
        inv = mock.Mock()
        for iface_name, method in (
            (IFACE_ROOT, "Raise"),
            (IFACE_ROOT, "Quit"),
            (IFACE_PLAYER, "Play"),
            (IFACE_PLAYER, "Pause"),
            (IFACE_PLAYER, "PlayPause"),
            (IFACE_PLAYER, "Stop"),
            (IFACE_PLAYER, "Next"),
            (IFACE_PLAYER, "Previous"),
        ):
            svc._on_method_call(None, None, OBJECT_PATH, iface_name, method, None, inv)
        self.assertEqual(inv.return_value.call_count, 8)
        self.assertEqual(
            events,
            [
                ("volume", 65),
                ("volume", 100),
                ("raise",),
                ("quit",),
                ("play",),
                ("pause",),
                ("play_pause",),
                ("stop",),
                ("next",),
                ("previous",),
            ],
        )


class TestI18n(unittest.TestCase):
    PLACEHOLDER_RE = re.compile(r"\{[0-9]+\}")
    BRAND_NAMES = (
        "OpenStreetMap",
        "CARTO",
        "Esri",
        "OpenTopoMap",
        "Radio Browser",
        "Natural Earth",
        "Maprisma Radio",
        "MusicBrainz",
        "YouTube Music",
        "Spotify",
        "M3U",
        "PLS",
        "JSON",
        "CSV",
        "HD",
        "GPS",
        "UTC",
        "3D",
    )

    def tearDown(self) -> None:
        i18n.clear_cache()
        i18n.set_language("en")

    def _collect_source_keys(self) -> set[str]:
        keys: set[str] = set()
        for folder in (ROOT / "radio", ROOT / "ui"):
            for py in sorted(folder.rglob("*.py")):
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_", "N_"):
                        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                            keys.add(node.args[0].value)
        for cat in CATEGORIES:
            keys.add(cat.label_key)
        for view in VIEW_TABS:
            keys.add(view.label_key)
        for skin in MAP_SKINS:
            keys.add(skin.label_key)
        return keys

    def test_all_8_translation_catalogs_complete_and_consistent(self) -> None:
        trans_dir = ROOT / "translations"
        expected_codes = [code for code, _name in i18n.SUPPORTED_LANGUAGES]
        self.assertEqual(set(expected_codes), {"en", "de", "fr", "es", "it", "pt", "nl", "pl"})

        source_keys = self._collect_source_keys()
        self.assertGreater(len(source_keys), 100)

        catalogs: dict[str, dict[str, str]] = {}
        for code in expected_codes:
            path = trans_dir / f"{code}.json"
            self.assertTrue(path.is_file(), f"Missing translation catalog: {path}")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)
            for k, v in data.items():
                self.assertIsInstance(k, str)
                self.assertIsInstance(v, str)
                self.assertTrue(v.strip(), f"Empty translation for {k!r} in {code}.json")
            catalogs[code] = data

        en_keys = set(catalogs["en"].keys())
        missing_from_en = source_keys - en_keys
        self.assertEqual(missing_from_en, set(), f"Source keys missing from en.json: {sorted(missing_from_en)}")

        for code, cat in catalogs.items():
            self.assertEqual(
                set(cat.keys()),
                en_keys,
                f"Key mismatch in {code}.json: missing={sorted(en_keys - set(cat))}, extra={sorted(set(cat) - en_keys)}",
            )
            for key, val in cat.items():
                en_ph = sorted(self.PLACEHOLDER_RE.findall(key))
                tr_ph = sorted(self.PLACEHOLDER_RE.findall(val))
                self.assertEqual(
                    tr_ph,
                    en_ph,
                    f"Placeholder mismatch for {key!r} in {code}.json: got {val!r}",
                )
                for brand in self.BRAND_NAMES:
                    if brand in key:
                        self.assertIn(
                            brand,
                            val,
                            f"Brand name {brand!r} altered for {key!r} in {code}.json: {val!r}",
                        )

    def test_runtime_language_resolution_and_translation(self) -> None:
        with mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8", "LC_MESSAGES": "", "LANG": ""}, clear=False):
            self.assertEqual(i18n.system_language(), "de")
            self.assertEqual(i18n.resolve_language("auto"), "de")
            self.assertEqual(i18n.resolve_language("fr"), "fr")
        with mock.patch.dict(os.environ, {"LC_ALL": "C", "LC_MESSAGES": "POSIX", "LANG": "ja_JP.UTF-8"}, clear=False):
            self.assertEqual(i18n.system_language(), "en")

        i18n.clear_cache()
        i18n.set_language("de")
        self.assertEqual(i18n._("Settings"), "Einstellungen")
        self.assertEqual(i18n._("{0} stations").format(42), "42 Sender")
        i18n.set_language("fr")
        self.assertEqual(i18n._("Settings"), "Paramètres")
        self.assertEqual(i18n._("Nonexistent fallback key"), "Nonexistent fallback key")


if __name__ == "__main__":
    unittest.main()
