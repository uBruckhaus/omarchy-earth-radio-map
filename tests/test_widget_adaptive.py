"""Tests for floating widget APP_ID, separate geometry, 3-tier adaptive WidgetPlayerView, and widget_animations."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401

from radio.mpv_player import PlaybackSnapshot  # noqa: E402
from radio.podcasts import PodcastStore  # noqa: E402
from radio.schedules import ScheduleDoc  # noqa: E402
from radio.station import RadioStation  # noqa: E402
from radio.stores import DEFAULT_SETTINGS, VALID_WIDGET_BACKGROUNDS, SettingsStore  # noqa: E402
from radio.topic_search import AudioContribution  # noqa: E402

try:
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, GLib, Gtk
    from ui import app as appmod
    from ui.theme import APP_SKINS, ThemeManager
    from ui.widget_background import WidgetBackgroundCanvas
    from ui.widget_player_view import (
        SNAP_SIZES,
        TIER_CARD,
        TIER_DRAWER,
        TIER_STRIP,
        WidgetPlayerView,
        next_snap_size,
        tier_for_height,
    )

    HAVE_DISPLAY = Gdk.Display.get_default() is not None
except (ImportError, ValueError):  # pragma: no cover
    appmod = None
    HAVE_DISPLAY = False


class _FakePlayer:
    def __init__(self, *, volume: int = 75, on_change=None, on_eof=None) -> None:
        self._volume = volume

    def snapshot(self) -> PlaybackSnapshot:
        return PlaybackSnapshot(status="stopped", station=None, volume=self._volume)

    def __getattr__(self, _name):
        return lambda *a, **k: None


class _NoMpris:
    def __init__(self, **_kw) -> None:
        pass

    def update(self, *_a) -> None:
        pass

    def set_queue_nav(self, **_kw) -> None:
        pass

    def dispose(self) -> None:
        pass


def _station(uuid: str, name: str) -> RadioStation:
    st = RadioStation.from_api_dict({
        "stationuuid": uuid,
        "name": name,
        "url": f"https://stream.example.org/{uuid}.mp3",
        "countrycode": "DE",
        "country": "Germany",
        "state": "Berlin",
        "tags": "news",
        "codec": "MP3",
        "bitrate": 128,
    })
    assert st is not None
    return st


class TestWidgetSettingsAndAppId(unittest.TestCase):
    def test_widget_size_and_animations_persistence(self) -> None:
        self.assertEqual(DEFAULT_SETTINGS["widget_size"], [380, 520])
        self.assertIs(DEFAULT_SETTINGS["widget_animations"], True)
        with tempfile.TemporaryDirectory(prefix="erm-widget-cfg-") as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            self.assertEqual(store.get("widget_size"), [380, 520])
            self.assertEqual(store.get("window_size"), [1260, 780])
            self.assertTrue(store.get("widget_animations"))

            store.set("widget_size", [380, 120])
            store.set("widget_animations", False)
            reloaded = SettingsStore(path)
            self.assertEqual(reloaded.get("widget_size"), [380, 120])
            self.assertEqual(reloaded.get("window_size"), [1260, 780])
            self.assertFalse(reloaded.get("widget_animations"))

            # Clamping and invalid values
            path.write_text('{"widget_size": [100, 50], "widget_animations": "no"}', encoding="utf-8")
            clamped = SettingsStore(path)
            self.assertEqual(clamped.get("widget_size"), [300, 110])
            self.assertTrue(clamped.get("widget_animations"))

            path.write_text('{"widget_size": [true, 500]}', encoding="utf-8")
            bad = SettingsStore(path)
            self.assertEqual(bad.get("widget_size"), [380, 520])

    def test_all_locales_have_widget_translations(self) -> None:
        import json

        keys = [
            "Widget animations",
            "Enable subtle pulse, equalizer, and transition animations in the Widget player",
            "Snap widget size (Strip / Card / Drawer)",
            "App skin",
            "Per-app color skin overriding the desktop theme",
            "Native",
            "Synthwave",
            "Cozy",
            "Terminal",
            "Disco",
            "Zen",
            "Widget background",
            "Animated background skin behind the Widget player controls",
            "None",
            "Aurora",
            "Mesh",
            "Synthwave grid",
            "CRT wave",
            "Rain",
            "Vinyl waves",
        ]
        trans_dir = ROOT / "translations"
        for lang in ("en", "de", "es", "fr", "it", "nl", "pl", "pt"):
            data = json.loads((trans_dir / f"{lang}.json").read_text(encoding="utf-8"))
            for key in keys:
                self.assertIn(key, data, f"{lang}.json missing {key!r}")
                self.assertTrue(data[key].strip(), f"{lang}.json empty {key!r}")

    def test_app_skin_persistence_and_theme_override(self) -> None:
        self.assertEqual(DEFAULT_SETTINGS["app_skin"], "native")
        with tempfile.TemporaryDirectory(prefix="erm-appskin-") as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            self.assertEqual(store.get("app_skin"), "native")
            for skin_id in ("synthwave", "cozy", "terminal", "disco", "zen"):
                store.set("app_skin", skin_id)
                self.assertEqual(SettingsStore(path).get("app_skin"), skin_id)
            path.write_text('{"app_skin": "bogus"}', encoding="utf-8")
            self.assertEqual(SettingsStore(path).get("app_skin"), "native")

        if appmod is not None:
            tm = ThemeManager(appearance="system", corners_mode="windows", app_skin="native")
            native_bg = tm.colors["background"]
            for skin_id, expected in APP_SKINS.items():
                tm.set_app_skin(skin_id)
                c = tm.colors
                self.assertEqual(c["accent"], expected["accent"])
                self.assertEqual(c["background"], expected["bg"])
                self.assertEqual(c["foreground"], expected["fg"])
                self.assertEqual(c["surface"], expected["surface"])
                self.assertEqual(c["border"], expected["border"])
            tm.set_app_skin("native")
            self.assertEqual(tm.colors["background"], native_bg)

    def test_widget_background_persistence_and_validation(self) -> None:
        self.assertEqual(DEFAULT_SETTINGS["widget_background"], "none")
        with tempfile.TemporaryDirectory(prefix="erm-wbg-") as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            self.assertEqual(store.get("widget_background"), "none")
            for bg_id in VALID_WIDGET_BACKGROUNDS:
                store.set("widget_background", bg_id)
                self.assertEqual(SettingsStore(path).get("widget_background"), bg_id)
            path.write_text('{"widget_background": "invalid_bg"}', encoding="utf-8")
            self.assertEqual(SettingsStore(path).get("widget_background"), "none")

    def test_no_hyprctl_dispatch_in_ui(self) -> None:
        for rel in ("ui/app.py", "ui/widget_player_view.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("hyprctl", src)

    @unittest.skipUnless(appmod is not None, "GTK4 unavailable")
    def test_resolve_app_id_for_flags_and_default_view(self) -> None:
        with tempfile.TemporaryDirectory(prefix="erm-appid-") as tmp:
            store = SettingsStore(Path(tmp) / "settings.json")
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.APP_ID, False))
            self.assertEqual(appmod.resolve_app_id(["--widget"], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--view", "widget"], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--toggle", "--widget"], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--view", "small"], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--view", "full"], store), (appmod.APP_ID, False))

            # Legacy settings.json with start_small_view=True survives unrelated saves.
            import json
            (Path(tmp) / "settings.json").write_text(json.dumps({"start_small_view": True}), encoding="utf-8")
            store.load()
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.WIDGET_APP_ID, True))
            store.set("volume", 45)
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.WIDGET_APP_ID, True))
            store.set("default_view", "full")
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.APP_ID, False))

            store.set("default_view", "widget")
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--full"], store), (appmod.APP_ID, False))

            store.set("default_view", "small")
            self.assertEqual(appmod.resolve_app_id([], store), (appmod.WIDGET_APP_ID, True))
            self.assertEqual(appmod.resolve_app_id(["--full"], store), (appmod.APP_ID, False))


@unittest.skipUnless(HAVE_DISPLAY, "GTK4 display unavailable")
class TestWidgetAdaptiveGtk(unittest.TestCase):
    def _make_view(self, *, animations_enabled: bool = True, snapped: list | None = None) -> WidgetPlayerView:
        return WidgetPlayerView(
            on_open_full_app=lambda: None,
            on_open_settings=lambda: None,
            on_open_schedule=lambda: None,
            on_add_schedule=lambda: None,
            on_toggle_play=lambda: None,
            on_stop=lambda: None,
            on_prev=lambda: None,
            on_next=lambda: None,
            on_seek=lambda _s: None,
            on_seek_relative=lambda _d: None,
            on_volume_changed=lambda _v: None,
            on_toggle_mute=lambda: None,
            on_copy_track=lambda: None,
            on_cancel_sleep=lambda: None,
            on_play_station=lambda _s: None,
            on_toggle_favorite_station=lambda _s: None,
            on_play_contribution=lambda _c: None,
            on_toggle_queue=lambda _c: None,
            is_in_queue=lambda _cid: False,
            on_play_podcast_show=lambda _p: None,
            on_toggle_favorite_podcast=lambda _p: None,
            on_expand_podcast_show=lambda _p: None,
            on_search_changed=lambda _q: None,
            on_search_submitted=lambda _q: None,
            on_set_schedule_enabled=lambda _i, _e: None,
            on_set_schedules_paused=lambda _p: None,
            on_dismiss_podcast_error=lambda: None,
            on_snap_size=(lambda w, h: snapped.append((w, h))) if snapped is not None else None,
            animations_enabled=animations_enabled,
        )

    def test_tier_for_height_and_snap_cycle(self) -> None:
        self.assertEqual(tier_for_height(110), TIER_STRIP)
        self.assertEqual(tier_for_height(219), TIER_STRIP)
        self.assertEqual(tier_for_height(220), TIER_CARD)
        self.assertEqual(tier_for_height(499), TIER_CARD)
        self.assertEqual(tier_for_height(500), TIER_DRAWER)
        # Hysteresis: resizing a little bit stays in the active tier
        self.assertEqual(tier_for_height(235, current_tier=TIER_STRIP), TIER_STRIP)
        self.assertEqual(tier_for_height(240, current_tier=TIER_STRIP), TIER_CARD)
        self.assertEqual(tier_for_height(460, current_tier=TIER_CARD), TIER_CARD)
        self.assertEqual(tier_for_height(205, current_tier=TIER_CARD), TIER_CARD)
        self.assertEqual(tier_for_height(450, current_tier=TIER_DRAWER), TIER_DRAWER)
        self.assertEqual(tier_for_height(439, current_tier=TIER_DRAWER), TIER_CARD)
        self.assertEqual(next_snap_size(120), SNAP_SIZES[1])
        self.assertEqual(next_snap_size(320), SNAP_SIZES[2])
        self.assertEqual(next_snap_size(560), SNAP_SIZES[0])

    def test_three_tier_layout_switching_and_strip_podcast_seek(self) -> None:
        snapped: list[tuple[int, int]] = []
        w = self._make_view(snapped=snapped)
        favs = [_station("s1", "Station One"), _station("s2", "Station Two")]
        ep = AudioContribution(
            id="ep-1",
            title="Podcast Episode",
            broadcaster="Desk",
            show_title="Tech Show",
            duration_sec=600,
            audio_url="https://cdn.example.org/ep1.mp3",
            provider_id="podcast_rss",
        )
        w.set_state(
            snapshot=PlaybackSnapshot(
                status="playing",
                station=None,
                volume=70,
                is_on_demand=True,
                contribution=ep,
                position_sec=120.0,
                duration_sec=600.0,
            ),
            fav_stations=favs,
            dir_stations=[],
            podcast_store=PodcastStore(),
            podcast_results=[],
            selected_podcast=None,
            selected_episodes=[],
            loading_podcast_id=None,
            podcast_feed_loading=False,
            podcast_feed_error=None,
            searching=False,
            schedule_book=ScheduleDoc(),
            schedule_timer_failed=False,
            sleep_seconds_left=0,
        )

        # Tier 3: Drawer
        w.set_viewport_height(460)
        self.assertEqual(w.current_tier, TIER_CARD)
        w.set_viewport_height(520)
        self.assertEqual(w.current_tier, TIER_DRAWER)
        self.assertFalse(w._strip_bar.get_visible())
        self.assertTrue(w._header_box.get_visible())
        self.assertTrue(w._hero.get_visible())
        self.assertFalse(w._preset_scroll.get_visible())
        self.assertTrue(w._scroll.get_visible())

        # Tier 2: Card
        w.set_viewport_height(320)
        self.assertEqual(w.current_tier, TIER_CARD)
        self.assertFalse(w._strip_bar.get_visible())
        self.assertTrue(w._header_box.get_visible())
        self.assertTrue(w._hero.get_visible())
        self.assertTrue(w._preset_scroll.get_visible())
        self.assertFalse(w._scroll.get_visible())

        # Tier 1: Strip
        w.set_viewport_height(120)
        self.assertEqual(w.current_tier, TIER_STRIP)
        self.assertTrue(w._strip_bar.get_visible())
        self.assertFalse(w._header_box.get_visible())
        self.assertFalse(w._hero.get_visible())
        self.assertFalse(w._preset_scroll.get_visible())
        self.assertFalse(w._scroll.get_visible())
        self.assertTrue(w._strip_seek_row.get_visible())

        # Snap button triggers callback
        w._strip_snap_btn.emit("clicked")
        self.assertEqual(snapped, [SNAP_SIZES[1]])

    def test_widget_animations_gating(self) -> None:
        w = self._make_view(animations_enabled=False)
        self.assertTrue(w.has_css_class("no-anim"))
        self.assertEqual(w._title_stack.get_transition_duration(), 0)
        self.assertEqual(w._play_stack.get_transition_duration(), 0)
        self.assertEqual(w._sched_revealer.get_transition_duration(), 0)
        self.assertFalse(w._header_dot._animations_setting)
        self.assertFalse(w._strip_dot._animations_setting)
        self.assertFalse(w._hero_eq._animations_setting)

        w.set_animations_enabled(True)
        self.assertFalse(w.has_css_class("no-anim"))
        self.assertTrue(w._header_dot._animations_setting)
        self.assertTrue(w._hero_eq._animations_setting)

    def test_widget_background_canvas_rendering_and_tick_gating(self) -> None:
        import cairo

        canvas = WidgetBackgroundCanvas(style="aurora", animations_enabled=False)
        self.assertEqual(canvas.style, "aurora")
        self.assertFalse(canvas.is_ticking)

        # Render every background style onto a Cairo ImageSurface without errors
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 380, 320)
        cr = cairo.Context(surface)
        for style in VALID_WIDGET_BACKGROUNDS:
            canvas.set_style(style)
            canvas._on_draw(canvas, cr, 380, 320)

        # Tick callback stays off when animations_enabled=False or style="none" or window hidden
        with (
            mock.patch.object(canvas, "get_realized", return_value=True),
            mock.patch.object(canvas, "get_visible", return_value=True),
            mock.patch("ui.widget_background._gtk_animations_enabled", return_value=True),
        ):
            canvas.set_style("aurora")
            canvas.set_animations_enabled(False)
            self.assertFalse(canvas.is_ticking)

            canvas.set_animations_enabled(True)
            self.assertTrue(canvas.is_ticking)

            canvas.set_window_visible(False)
            self.assertFalse(canvas.is_ticking)

            canvas.set_window_visible(True)
            self.assertTrue(canvas.is_ticking)

            canvas.set_style("none")
            self.assertFalse(canvas.is_ticking)

        # Hooked into WidgetPlayerView
        w = self._make_view(animations_enabled=True)
        w.set_background_style("synthwave_grid")
        self.assertEqual(w._bg_canvas.style, "synthwave_grid")
        w.set_animations_enabled(False)
        self.assertFalse(w._bg_canvas._animations_setting)
        self.assertFalse(w._bg_canvas.is_ticking)

    def test_app_widget_mode_uses_widget_app_id_and_separate_geometry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="erm-app-geom-") as tmp:
            with (
                mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}),
                mock.patch.object(appmod, "MpvPlayer", _FakePlayer),
                mock.patch.object(appmod, "MprisService", _NoMpris),
            ):
                app = appmod.EarthRadioApp(initial_args=["--widget"])
                self.assertEqual(app.get_application_id(), appmod.WIDGET_APP_ID)
                self.assertEqual(GLib.get_prgname(), appmod.WIDGET_APP_ID)
                self.assertTrue(app._widget_view)

                app._build_window()
                assert app._window is not None
                self.assertEqual(app._window.get_default_size(), (380, 520))

                # _snap_widget_size writes widget_size without touching window_size
                app._snap_widget_size(380, 120)
                self.assertEqual(app.settings_store.get("widget_size"), [380, 120])
                self.assertEqual(app.settings_store.get("window_size"), [1260, 780])
                self.assertEqual(app._widget_view_ctrl.current_tier, TIER_STRIP)

    def test_overlay_anchor_parsing_and_margin_clamping(self) -> None:
        self.assertEqual(appmod.parse_anchor_arg("top:840"), ("top", 840))
        self.assertEqual(appmod.parse_anchor_arg("BOTTOM:120"), ("bottom", 120))
        self.assertEqual(appmod.parse_anchor_arg("left:400"), ("left", 400))
        self.assertEqual(appmod.parse_anchor_arg("right:0"), ("right", 0))
        self.assertIsNone(appmod.parse_anchor_arg("center:100"))
        self.assertIsNone(appmod.parse_anchor_arg("top:-5"))
        self.assertIsNone(appmod.parse_anchor_arg("top:99999"))
        self.assertIsNone(appmod.parse_anchor_arg("invalid"))
        self.assertIsNone(appmod.parse_anchor_arg(None))

        # No anchor -> top-right default
        self.assertEqual(
            appmod.compute_overlay_margins(380, 520, 1920, 1080, None, gap=8),
            ("end", "start", 0, 8, 8, 0),
        )
        # Centered under top bar icon at x=960 -> 960 - 190 = 770
        self.assertEqual(
            appmod.compute_overlay_margins(380, 520, 1920, 1080, ("top", 960), gap=8),
            ("start", "start", 770, 0, 8, 0),
        )
        # Clamped to left edge
        self.assertEqual(
            appmod.compute_overlay_margins(380, 520, 1920, 1080, ("top", 20), gap=8),
            ("start", "start", 8, 0, 8, 0),
        )
        # Clamped to right edge (1920 - 380 - 8 = 1532)
        self.assertEqual(
            appmod.compute_overlay_margins(380, 520, 1920, 1080, ("top", 1910), gap=8),
            ("start", "start", 1532, 0, 8, 0),
        )
        # Bottom bar anchor
        self.assertEqual(
            appmod.compute_overlay_margins(380, 520, 1920, 1080, ("bottom", 500), gap=8),
            ("start", "end", 310, 0, 0, 8),
        )

    def test_widget_and_small_views_use_layer_shell_overlay_when_supported(self) -> None:
        class _FakeLayerShell:
            class Layer:
                OVERLAY = "OVERLAY"

            class KeyboardMode:
                ON_DEMAND = "ON_DEMAND"

            class Edge:
                TOP = "TOP"
                BOTTOM = "BOTTOM"
                LEFT = "LEFT"
                RIGHT = "RIGHT"

            def __init__(self) -> None:
                self.calls: list[tuple] = []

            def is_supported(self) -> bool:
                return True

            def init_for_window(self, win) -> None:
                self.calls.append(("init", win))

            def set_namespace(self, win, ns: str) -> None:
                self.calls.append(("namespace", ns))

            def set_layer(self, win, layer) -> None:
                self.calls.append(("layer", layer))

            def set_keyboard_mode(self, win, mode) -> None:
                self.calls.append(("keyboard", mode))

            def set_anchor(self, win, edge, anchored: bool) -> None:
                self.calls.append(("anchor", edge, anchored))

            def set_exclusive_zone(self, win, zone: int) -> None:
                self.calls.append(("exclusive", zone))

        for cli_args, expect_widget, expect_small in (
            (["--widget", "--anchor", "top:900"], True, False),
            (["--view", "small", "--anchor", "top:900"], False, True),
        ):
            with tempfile.TemporaryDirectory(prefix="erm-overlay-") as tmp:
                fake_ls = _FakeLayerShell()
                with (
                    mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}),
                    mock.patch.object(appmod, "MpvPlayer", _FakePlayer),
                    mock.patch.object(appmod, "MprisService", _NoMpris),
                    mock.patch.object(appmod, "Gtk4LayerShell", fake_ls),
                ):
                    app = appmod.EarthRadioApp(initial_args=cli_args)
                    self.assertEqual(app.get_application_id(), appmod.WIDGET_APP_ID)
                    self.assertEqual(app._widget_view, expect_widget)
                    self.assertEqual(app._small_view, expect_small)

                    app._build_window()
                    self.assertTrue(app._overlay_mode)
                    self.assertIsNotNone(app._overlay_card)
                    self.assertIsNotNone(app._overlay_backdrop)
                    self.assertIsNotNone(app._overlay_grip)
                    self.assertIn(("namespace", appmod.OVERLAY_NAMESPACE), fake_ls.calls)
                    self.assertIn(("layer", "OVERLAY"), fake_ls.calls)
                    self.assertIn(("keyboard", "ON_DEMAND"), fake_ls.calls)
                    self.assertIn(("exclusive", 0), fake_ls.calls)
                    for edge in ("TOP", "BOTTOM", "LEFT", "RIGHT"):
                        self.assertIn(("anchor", edge, True), fake_ls.calls)

                    if expect_widget:
                        app._snap_widget_size(380, 120)
                        self.assertEqual(app._overlay_card_size, (380, 120))
                        self.assertEqual(app.settings_store.get("widget_size"), [380, 120])
                        self.assertEqual(app._widget_view_ctrl.current_tier, TIER_STRIP)
                        _wmin, wnat, _b1, _b2 = app._overlay_card.measure(Gtk.Orientation.HORIZONTAL, -1)
                        _hmin, hnat, _b3, _b4 = app._overlay_card.measure(Gtk.Orientation.VERTICAL, -1)
                        inner_w = wnat - app._overlay_card.get_margin_start() - app._overlay_card.get_margin_end()
                        inner_h = hnat - app._overlay_card.get_margin_top() - app._overlay_card.get_margin_bottom()
                        self.assertGreaterEqual(inner_w, 380)
                        self.assertLessEqual(inner_w, 384)  # 380 + optional 1px CSS border each side
                        self.assertGreaterEqual(inner_h, 120)
                        self.assertLessEqual(inner_h, 124)
                    if expect_small:
                        assert app._now_bar is not None
                        self.assertTrue(app._now_bar.narrow)

        # Full view must NOT become a layer-shell overlay even when Gtk4LayerShell is supported
        with tempfile.TemporaryDirectory(prefix="erm-full-") as tmp:
            fake_ls = _FakeLayerShell()
            with (
                mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}),
                mock.patch.object(appmod, "MpvPlayer", _FakePlayer),
                mock.patch.object(appmod, "MprisService", _NoMpris),
                mock.patch.object(appmod, "Gtk4LayerShell", fake_ls),
            ):
                app = appmod.EarthRadioApp(initial_args=["--full"])
                self.assertEqual(app.get_application_id(), appmod.APP_ID)
                app._build_window()
                self.assertFalse(app._overlay_mode)
                self.assertEqual(fake_ls.calls, [])

    def test_now_playing_bar_transport_grouping_and_narrow_reflow(self) -> None:
        from ui.now_playing_bar import NowPlayingBar

        bar = NowPlayingBar(
            on_toggle_play=lambda: None,
            on_stop=lambda: None,
            on_toggle_favorite=lambda: None,
            on_focus_station=lambda: None,
            on_surprise=lambda: None,
            on_volume_changed=lambda _v: None,
            on_toggle_mute=lambda: None,
            on_prev=lambda: None,
            on_next=lambda: None,
            on_open_queue=lambda: None,
        )
        # Transport cluster holds Prev, Play/Pause, Next, Stop (not Favorite)
        self.assertIs(bar._play_btn.get_parent(), bar._transport_box)
        self.assertIs(bar._stop_btn.get_parent(), bar._transport_box)
        self.assertIs(bar._prev_btn.get_parent(), bar._transport_box)
        self.assertIs(bar._next_btn.get_parent(), bar._transport_box)
        self.assertIs(bar._fav_btn.get_parent(), bar._actions_box)

        # Wide default: single row, inline volume visible, popover volume hidden
        self.assertFalse(bar.narrow)
        self.assertFalse(bar._narrow_ctrl_row.get_visible())
        self.assertTrue(bar._vol_box.get_visible())
        self.assertFalse(bar._vol_pop_btn.get_visible())
        self.assertIs(bar._transport_box.get_parent(), bar._main_row)

        # Narrow (Mini-player): two rows, transport + actions on bottom row, popover volume shown
        bar.set_narrow(True)
        self.assertTrue(bar.narrow)
        self.assertTrue(bar._narrow_ctrl_row.get_visible())
        self.assertFalse(bar._vol_box.get_visible())
        self.assertTrue(bar._vol_pop_btn.get_visible())
        self.assertIs(bar._transport_box.get_parent(), bar._narrow_ctrl_row)
        self.assertIs(bar._actions_box.get_parent(), bar._narrow_ctrl_row)

        # Back to wide: restores single row
        bar.set_narrow(False)
        self.assertFalse(bar.narrow)
        self.assertFalse(bar._narrow_ctrl_row.get_visible())
        self.assertTrue(bar._vol_box.get_visible())
        self.assertFalse(bar._vol_pop_btn.get_visible())
        self.assertIs(bar._transport_box.get_parent(), bar._main_row)


if __name__ == "__main__":
    unittest.main()
