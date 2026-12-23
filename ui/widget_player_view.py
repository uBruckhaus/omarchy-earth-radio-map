"""Compact, day-to-day GTK4 Widget Player view for Earth Radio Map.

Features:
- Translucent-friendly Now Playing hero card with pulsing live dot, 4-bar equalizer,
  tactile play/pause button, scroll-wheel volume, drag-safe seek, sleep timer chip,
  copy-track click, and station/podcast favorite toggle
- Header schedule pill, next-schedule strip, collapsible inline schedule drawer
  (toggle entries, pause all, quick-add, manage), and per-station schedule badges
- Unified search across favorites, radio directory, and podcasts + All/Stations/Podcasts chips
- Full podcast support: Continue listening resumable episodes, active show highlight,
  feed loading spinner, dismissible error banner, deduplicated subscriptions, and
  inline expandable episode drawer with Up Next queue toggle
- Respects GTK animation preferences (gtk-enable-animations) and pauses all tick callbacks
  when idle, paused, unrealized, or hidden
- Uses set_text() / plain text everywhere (never Pango markup on untrusted strings)
"""

from __future__ import annotations

import math
import time
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from radio.i18n import _
from radio.mpv_player import PlaybackSnapshot
from radio.playlists import AudioPlaylist
from radio.podcasts import PodcastProgress, PodcastShow, PodcastStore, podcast_progress_key
from radio.schedule_text import duration_label, format_relative, format_time, format_when, repeat_label
from radio.schedules import ScheduleDoc, ScheduleEntry, local_zone
from radio.station import RadioStation
from radio.streaming import StreamingItem
from radio.topic_search import AudioContribution, format_duration
from radio.world_data import hex_to_rgb
from .input_guard import guard_text_field
from .responsive import WidthWatcher
from .widget_background import WidgetBackgroundCanvas


TIER_STRIP = "strip"
TIER_CARD = "card"
TIER_DRAWER = "drawer"
SNAP_SIZES: tuple[tuple[int, int], ...] = ((380, 120), (380, 320), (400, 560))


def tier_for_height(height: int, current_tier: str | None = None) -> str:
    """Return adaptive widget layout tier for a given viewport height with hysteresis."""
    if current_tier == TIER_STRIP:
        if height >= 500:
            return TIER_DRAWER
        if height >= 240:
            return TIER_CARD
        return TIER_STRIP
    if current_tier == TIER_CARD:
        if height < 200:
            return TIER_STRIP
        if height >= 500:
            return TIER_DRAWER
        return TIER_CARD
    if current_tier == TIER_DRAWER:
        if height < 200:
            return TIER_STRIP
        if height < 440:
            return TIER_CARD
        return TIER_DRAWER
    if height < 220:
        return TIER_STRIP
    if height < 500:
        return TIER_CARD
    return TIER_DRAWER


def next_snap_size(height: int, current_tier: str | None = None) -> tuple[int, int]:
    """Cycle Strip (380x120) -> Card (380x320) -> Drawer (400x560) based on current tier/height."""
    tier = current_tier if current_tier in (TIER_STRIP, TIER_CARD, TIER_DRAWER) else tier_for_height(height)
    if tier == TIER_STRIP:
        return SNAP_SIZES[1]
    if tier == TIER_CARD:
        return SNAP_SIZES[2]
    return SNAP_SIZES[0]


def _animations_enabled() -> bool:
    try:
        settings = Gtk.Settings.get_default()
        if settings is None:
            return True
        return bool(settings.get_property("gtk-enable-animations"))
    except Exception:
        return True


def _clear_box(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _plain_label(
    text: str = "",
    *,
    css: tuple[str, ...] = (),
    ellipsize: bool = False,
    xalign: float = 0.0,
    wrap: bool = False,
    max_lines: int = 0,
) -> Gtk.Label:
    lbl = Gtk.Label()
    lbl.set_use_markup(False)
    lbl.set_text(text)
    lbl.set_xalign(xalign)
    for cls in css:
        lbl.add_css_class(cls)
    if ellipsize:
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(1)
    if wrap:
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if max_lines > 0:
        lbl.set_lines(max_lines)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
    return lbl


class _PulsingDot(Gtk.DrawingArea):
    """Smooth 14x14 breathing beacon dot when active (stops cleanly when idle or reduced motion)."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(14)
        self.set_content_height(14)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._on_draw)
        self._active = False
        self._visible_win = True
        self._animations_setting = True
        self._color_rgb = (0.40, 0.79, 0.55)
        self._tick_id = 0
        self._phase = 0.0
        self.connect("realize", lambda _w: self._sync_tick())
        self.connect("unrealize", lambda _w: self._stop_tick())
        self.connect("map", lambda _w: self._sync_tick())
        self.connect("unmap", lambda _w: self._stop_tick())
        self.connect("notify::visible", lambda _w, _p: self._sync_tick())

    def set_animations_enabled(self, enabled: bool) -> None:
        self._animations_setting = bool(enabled)
        self._sync_tick()
        self.queue_draw()

    def set_state(self, *, active: bool, hex_color: str) -> None:
        self._active = bool(active)
        self._color_rgb = hex_to_rgb(hex_color)
        self._sync_tick()
        self.queue_draw()

    def set_window_visible(self, visible: bool) -> None:
        self._visible_win = bool(visible)
        self._sync_tick()

    def _stop_tick(self) -> None:
        if self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _sync_tick(self) -> None:
        want = (
            self._active
            and self._visible_win
            and self._animations_setting
            and self.get_visible()
            and self.get_mapped()
            and _animations_enabled()
        )
        if want and self._tick_id == 0:
            self._last_draw = 0.0
            self._tick_id = self.add_tick_callback(self._on_tick)
        elif not want and self._tick_id != 0:
            self._stop_tick()
            self._phase = 0.0

    def _on_tick(self, _widget, _clock) -> bool:
        if not (
            self._active
            and self._visible_win
            and self._animations_setting
            and self.get_visible()
            and self.get_mapped()
            and _animations_enabled()
        ):
            self._tick_id = 0
            return False
        now = time.monotonic()
        if now - getattr(self, "_last_draw", 0.0) < 0.033:
            return True
        self._last_draw = now
        self._phase = 0.5 - 0.5 * math.cos(now * 2.2)
        self.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        cx = width * 0.5
        cy = height * 0.5
        r, g, b = self._color_rgb
        if self._active:
            halo_r = 4.5 + 2.5 * self._phase
            halo_a = 0.28 * (1.0 - self._phase * 0.55)
            cr.set_source_rgba(r, g, b, halo_a)
            cr.arc(cx, cy, halo_r, 0, 2 * math.pi)
            cr.fill()
        cr.set_source_rgba(r, g, b, 0.95 if self._active else 0.65)
        cr.arc(cx, cy, 4.0, 0, 2 * math.pi)
        cr.fill()


class _WidgetEqualizer(Gtk.DrawingArea):
    """Compact 4-bar equalizer (static bars if paused or animations disabled)."""

    def __init__(self, *, playing: bool = True, hex_color: str = "#66c98b") -> None:
        super().__init__()
        self.set_content_width(15)
        self.set_content_height(12)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._on_draw)
        self._playing = bool(playing)
        self._visible_win = True
        self._animations_setting = True
        self._color_rgb = hex_to_rgb(hex_color)
        self._tick_id = 0
        self._phase = 0.0
        self.connect("realize", lambda _w: self._sync_tick())
        self.connect("unrealize", lambda _w: self._stop_tick())
        self.connect("map", lambda _w: self._sync_tick())
        self.connect("unmap", lambda _w: self._stop_tick())
        self.connect("notify::visible", lambda _w, _p: self._sync_tick())

    def set_animations_enabled(self, enabled: bool) -> None:
        self._animations_setting = bool(enabled)
        self._sync_tick()
        self.queue_draw()

    def set_state(self, *, playing: bool, hex_color: str) -> None:
        self._playing = bool(playing)
        self._color_rgb = hex_to_rgb(hex_color)
        self._sync_tick()
        self.queue_draw()

    def set_window_visible(self, visible: bool) -> None:
        self._visible_win = bool(visible)
        self._sync_tick()

    def _stop_tick(self) -> None:
        if self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _sync_tick(self) -> None:
        want = (
            self._playing
            and self._visible_win
            and self._animations_setting
            and self.get_visible()
            and self.get_mapped()
            and _animations_enabled()
        )
        if want and self._tick_id == 0:
            self._last_draw = 0.0
            self._tick_id = self.add_tick_callback(self._on_tick)
        elif not want and self._tick_id != 0:
            self._stop_tick()

    def _on_tick(self, _widget, _clock) -> bool:
        if not (
            self._playing
            and self._visible_win
            and self._animations_setting
            and self.get_visible()
            and self.get_mapped()
            and _animations_enabled()
        ):
            self._tick_id = 0
            return False
        now = time.monotonic()
        if now - getattr(self, "_last_draw", 0.0) < 0.033:
            return True
        self._last_draw = now
        self._phase = now * 5.6
        self.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        bars = 4
        gap = 1.4
        bar_w = (width - gap * (bars - 1)) / bars
        r, g, b = self._color_rgb
        cr.set_source_rgba(r, g, b, 0.95)
        static_h = (0.45, 0.90, 0.62, 0.80)
        freqs = (1.0, 1.85, 0.9, 1.55)
        offsets = (0.0, 1.1, 2.3, 0.6)
        animated = self._playing and self._animations_setting and _animations_enabled()
        for i in range(bars):
            if animated:
                val = 0.28 + 0.72 * abs(math.sin(self._phase * freqs[i] + offsets[i]))
            else:
                val = static_h[i]
            bh = max(2.0, height * val)
            x = i * (bar_w + gap)
            y = height - bh
            cr.rectangle(x, y, bar_w, bh)
            cr.fill()


class WidgetPlayerView(Gtk.Box):
    """Single-column sleek Widget Player for quick day-to-day listening."""

    def __init__(
        self,
        *,
        on_open_full_app: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_open_schedule: Callable[[], None],
        on_add_schedule: Callable[[], None],
        on_toggle_play: Callable[[], None],
        on_stop: Callable[[], None],
        on_prev: Callable[[], None],
        on_next: Callable[[], None],
        on_seek: Callable[[float], None],
        on_seek_relative: Callable[[float], None],
        on_volume_changed: Callable[[int], None],
        on_toggle_mute: Callable[[], None],
        on_copy_track: Callable[[], None],
        on_cancel_sleep: Callable[[], None],
        on_play_station: Callable[[RadioStation], None],
        on_toggle_favorite_station: Callable[[RadioStation], None],
        on_play_contribution: Callable[[AudioContribution], None],
        on_toggle_queue: Callable[[AudioContribution], None],
        is_in_queue: Callable[[str], bool],
        on_play_podcast_show: Callable[[PodcastShow], None],
        on_toggle_favorite_podcast: Callable[[PodcastShow], None],
        on_expand_podcast_show: Callable[[PodcastShow], None],
        on_search_changed: Callable[[str], None],
        on_search_submitted: Callable[[str], None],
        on_set_schedule_enabled: Callable[[str, bool], None],
        on_set_schedules_paused: Callable[[bool], None],
        on_dismiss_podcast_error: Callable[[], None],
        on_snap_size: Callable[[int, int], None] | None = None,
        on_play_streaming: Callable[[StreamingItem], None] | None = None,
        on_streaming_play_pause: Callable[[], None] | None = None,
        on_streaming_prev: Callable[[], None] | None = None,
        on_streaming_next: Callable[[], None] | None = None,
        on_play_playlist: Callable[[str], None] | None = None,
        on_add_to_playlist: Callable[[AudioContribution], None] | None = None,
        animations_enabled: bool = True,
        background_style: str = "none",
        background_color: str = "rainbow",
        bg_color: str = "#161924",
        fg_color: str = "#e5eaf5",
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("erm-widget-root")
        self.set_vexpand(True)
        self.set_hexpand(True)

        self._cb_open_full = on_open_full_app
        self._cb_open_settings = on_open_settings
        self._cb_open_schedule = on_open_schedule
        self._cb_add_schedule = on_add_schedule
        self._cb_toggle_play = on_toggle_play
        self._cb_stop = on_stop
        self._cb_prev = on_prev
        self._cb_next = on_next
        self._cb_seek = on_seek
        self._cb_seek_rel = on_seek_relative
        self._cb_vol = on_volume_changed
        self._cb_mute = on_toggle_mute
        self._cb_copy = on_copy_track
        self._cb_cancel_sleep = on_cancel_sleep
        self._cb_play_station = on_play_station
        self._cb_toggle_fav_station = on_toggle_favorite_station
        self._cb_play_contrib = on_play_contribution
        self._cb_toggle_queue = on_toggle_queue
        self._cb_in_queue = is_in_queue
        self._cb_play_pod_show = on_play_podcast_show
        self._cb_toggle_fav_pod = on_toggle_favorite_podcast
        self._cb_expand_pod = on_expand_podcast_show
        self._cb_search_changed = on_search_changed
        self._cb_search_submit = on_search_submitted
        self._cb_sched_enabled = on_set_schedule_enabled
        self._cb_sched_paused = on_set_schedules_paused
        self._cb_dismiss_pod_err = on_dismiss_podcast_error
        self._cb_snap_size = on_snap_size
        self._cb_play_streaming = on_play_streaming
        self._cb_streaming_play_pause = on_streaming_play_pause
        self._cb_streaming_prev = on_streaming_prev
        self._cb_streaming_next = on_streaming_next
        self._cb_play_playlist = on_play_playlist
        self._cb_add_to_playlist = on_add_to_playlist

        self._filter = "all"  # all | stations | podcasts | playlists
        self._playlists: list[AudioPlaylist] = []
        self._active_playlist_id: str | None = None
        self._query = ""
        self._schedules_expanded = False
        self._expanded_podcast_id: str | None = None
        self._dragging_seek = False
        self._seek_commit_timer = 0
        self._pending_seek_sec: float | None = None
        self._suppress_vol = False
        self._suppress_seek = False
        self._suppress_search = False
        self._window_visible = True
        self._animations_setting = bool(animations_enabled)
        self._tier = TIER_DRAWER
        self._tier_resolved = False
        self._last_alloc_height = 0
        self._pending_tier_id = 0
        self._accent = "#3584e4"
        self._green = "#34d399"
        self._red = "#e06c75"
        self._bg_color = bg_color
        self._fg_color = fg_color
        self._background_style = background_style
        self._background_color = background_color

        # Cached snapshot state for re-renders
        self._snap = PlaybackSnapshot(status="stopped", station=None, volume=75)
        self._fav_stations: list[RadioStation] = []
        self._dir_stations: list[RadioStation] = []
        self._podcast_store: PodcastStore | None = None
        self._podcast_results: list[PodcastShow] = []
        self._selected_podcast: PodcastShow | None = None
        self._selected_episodes: list[AudioContribution] = []
        self._loading_podcast_id: str | None = None
        self._podcast_feed_loading = False
        self._podcast_feed_error: str | None = None
        self._searching = False
        self._schedule_book: ScheduleDoc = ScheduleDoc()
        self._schedule_timer_failed = False
        self._sleep_seconds_left = 0
        self._streaming_now: dict[str, Any] | None = None
        self._streaming_favorites: list[StreamingItem] = []
        self._row_equalizers: list[_WidgetEqualizer] = []

        self._build_ui()
        self.set_animations_enabled(self._animations_setting)

    def _build_ui(self) -> None:
        self._bg_overlay = Gtk.Overlay()
        self._bg_overlay.set_vexpand(True)
        self._bg_overlay.set_hexpand(True)
        self._bg_canvas = WidgetBackgroundCanvas(
            style=self._background_style,
            color_palette=self._background_color,
            animations_enabled=self._animations_setting,
            accent=self._accent,
            bg=self._bg_color,
            fg=self._fg_color,
            green=self._green,
        )
        self._bg_overlay.set_child(self._bg_canvas)
        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._content_box.set_margin_top(10)
        self._content_box.set_margin_bottom(10)
        self._content_box.set_margin_start(10)
        self._content_box.set_margin_end(10)
        self._content_box.set_vexpand(True)
        self._content_box.set_hexpand(True)
        self._bg_overlay.add_overlay(self._content_box)
        self.append(self._bg_overlay)

        # 0. Tier 1: Micro / Horizontal Strip (height < 220)
        self._strip_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._strip_bar.add_css_class("erm-widget-strip")
        self._strip_bar.set_valign(Gtk.Align.CENTER)
        strip_scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        strip_scroll.connect("scroll", self._on_hero_scroll)
        self._strip_bar.add_controller(strip_scroll)

        strip_art_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        strip_art_wrap.set_valign(Gtk.Align.CENTER)
        self._strip_art = Gtk.Label(label="◉")
        self._strip_art.add_css_class("erm-widget-art")
        self._strip_art.set_valign(Gtk.Align.CENTER)
        strip_art_wrap.append(self._strip_art)
        self._strip_dot = _PulsingDot()
        strip_art_wrap.append(self._strip_dot)
        self._strip_bar.append(strip_art_wrap)

        strip_meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        strip_meta.set_hexpand(True)
        strip_meta.set_valign(Gtk.Align.CENTER)
        self._strip_title = _plain_label(_("Ready to listen"), css=("erm-station-name",), ellipsize=True)
        strip_meta.append(self._strip_title)

        self._strip_sub_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._strip_eq = _WidgetEqualizer(playing=False, hex_color=self._accent)
        self._strip_eq.set_visible(False)
        self._strip_sub_row.append(self._strip_eq)
        self._strip_sub = _plain_label(_("Pick a favorite or search below"), css=("erm-muted",), ellipsize=True)
        self._strip_sub.set_hexpand(True)
        self._strip_sub_row.append(self._strip_sub)
        strip_meta.append(self._strip_sub_row)

        self._strip_seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._strip_seek_row.set_visible(False)
        self._strip_pos_lbl = _plain_label("0:00", css=("erm-muted",))
        self._strip_seek_row.append(self._strip_pos_lbl)
        self._strip_seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._strip_seek.set_draw_value(False)
        self._strip_seek.set_hexpand(True)
        self._strip_seek.set_tooltip_text(_("Playback position"))
        self._strip_seek.connect("change-value", self._on_seek_change_value)
        strip_drag = Gtk.GestureClick.new()
        strip_drag.connect("pressed", lambda _g, _n, _x, _y: self._set_dragging_seek(True))
        strip_drag.connect("released", lambda _g, _n, _x, _y: self._finish_seek_drag())
        self._strip_seek.add_controller(strip_drag)
        self._strip_seek_row.append(self._strip_seek)
        self._strip_dur_lbl = _plain_label("0:00", css=("erm-muted",))
        self._strip_seek_row.append(self._strip_dur_lbl)
        strip_meta.append(self._strip_seek_row)
        self._strip_bar.append(strip_meta)

        self._strip_prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        self._strip_prev_btn.add_css_class("erm-btn")
        self._strip_prev_btn.set_focus_on_click(False)
        self._strip_prev_btn.set_valign(Gtk.Align.CENTER)
        self._strip_prev_btn.set_tooltip_text(_("Previous station"))
        self._strip_prev_btn.connect("clicked", self._on_prev_clicked)
        self._strip_bar.append(self._strip_prev_btn)

        self._strip_play_btn = Gtk.Button()
        self._strip_play_btn.add_css_class("erm-widget-play-btn")
        self._strip_play_btn.set_focus_on_click(False)
        self._strip_play_btn.set_valign(Gtk.Align.CENTER)
        self._strip_play_btn.set_tooltip_text(_("Play"))
        self._strip_play_stack = Gtk.Stack()
        self._strip_play_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._strip_play_stack.set_transition_duration(150 if self._animations_active() else 0)
        self._strip_play_stack.add_named(Gtk.Label(label="▶"), "play")
        self._strip_play_stack.add_named(Gtk.Label(label="⏸"), "pause")
        self._strip_play_spinner = Gtk.Spinner()
        self._strip_play_stack.add_named(self._strip_play_spinner, "busy")
        self._strip_play_btn.set_child(self._strip_play_stack)
        self._strip_play_btn.connect("clicked", lambda _b: self._on_play_clicked())
        self._strip_bar.append(self._strip_play_btn)

        self._strip_next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self._strip_next_btn.add_css_class("erm-btn")
        self._strip_next_btn.set_focus_on_click(False)
        self._strip_next_btn.set_valign(Gtk.Align.CENTER)
        self._strip_next_btn.set_tooltip_text(_("Next station"))
        self._strip_next_btn.connect("clicked", self._on_next_clicked)
        self._strip_bar.append(self._strip_next_btn)

        self._strip_vol_btn = Gtk.MenuButton(label="󰕾")
        self._strip_vol_btn.add_css_class("erm-btn")
        self._strip_vol_btn.set_focus_on_click(False)
        self._strip_vol_btn.set_valign(Gtk.Align.CENTER)
        self._strip_vol_btn.set_tooltip_text(_("Volume"))
        vol_pop = Gtk.Popover()
        vol_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        vol_box.set_margin_top(6)
        vol_box.set_margin_bottom(6)
        vol_box.set_margin_start(8)
        vol_box.set_margin_end(8)
        self._strip_mute_btn = Gtk.Button(label="󰕾")
        self._strip_mute_btn.add_css_class("erm-btn")
        self._strip_mute_btn.set_focus_on_click(False)
        self._strip_mute_btn.connect("clicked", lambda _b: self._cb_mute())
        vol_box.append(self._strip_mute_btn)
        self._strip_vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._strip_vol_scale.set_draw_value(False)
        self._strip_vol_scale.set_size_request(110, -1)
        self._strip_vol_scale.set_value(75)
        self._strip_vol_scale.connect("value-changed", self._on_vol_changed)
        vol_box.append(self._strip_vol_scale)
        vol_pop.set_child(vol_box)
        self._strip_vol_btn.set_popover(vol_pop)
        self._strip_bar.append(self._strip_vol_btn)

        self._strip_snap_btn = Gtk.Button(label="◰")
        self._strip_snap_btn.add_css_class("erm-btn")
        self._strip_snap_btn.set_focus_on_click(False)
        self._strip_snap_btn.set_valign(Gtk.Align.CENTER)
        self._strip_snap_btn.set_tooltip_text(_("Snap widget size (Strip / Card / Drawer)"))
        self._strip_snap_btn.connect("clicked", self._on_snap_clicked)
        self._strip_bar.append(self._strip_snap_btn)

        self._strip_full_btn = Gtk.Button(label="⤢")
        self._strip_full_btn.add_css_class("erm-btn")
        self._strip_full_btn.set_focus_on_click(False)
        self._strip_full_btn.set_valign(Gtk.Align.CENTER)
        self._strip_full_btn.set_tooltip_text(_("Open Full App"))
        self._strip_full_btn.connect("clicked", lambda _b: self._cb_open_full())
        self._strip_bar.append(self._strip_full_btn)
        self._strip_bar.set_visible(False)
        self._strip_watcher = WidthWatcher(self._strip_bar, self._on_strip_width)
        self._strip_watcher.set_visible(False)
        self._content_box.append(self._strip_watcher)

        # 1. Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._header_box = hdr
        self._header_dot = _PulsingDot()
        hdr.append(self._header_dot)

        title = _plain_label(_("Audio Atlas"), css=("erm-title",), ellipsize=True)
        title.set_hexpand(True)
        hdr.append(title)

        self._sched_header_btn = Gtk.Button()
        self._sched_header_btn.add_css_class("erm-btn")
        self._sched_header_btn.set_focus_on_click(False)
        self._sched_header_btn.set_tooltip_text(_("Schedule"))
        self._sched_header_btn.connect("clicked", lambda _b: self._toggle_schedules_drawer())
        hdr.append(self._sched_header_btn)

        self._snap_btn = Gtk.Button(label="◰")
        self._snap_btn.add_css_class("erm-btn")
        self._snap_btn.set_focus_on_click(False)
        self._snap_btn.set_tooltip_text(_("Snap widget size (Strip / Card / Drawer)"))
        self._snap_btn.connect("clicked", self._on_snap_clicked)
        hdr.append(self._snap_btn)

        self._full_btn = Gtk.Button(label=f"⤢ {_('Full app')}")
        self._full_btn.add_css_class("erm-btn")
        self._full_btn.set_focus_on_click(False)
        self._full_btn.set_tooltip_text(_("Open Full App"))
        self._full_btn.connect("clicked", lambda _b: self._cb_open_full())
        hdr.append(self._full_btn)

        self._settings_btn = Gtk.Button(label="󰒓")
        self._settings_btn.add_css_class("erm-btn")
        self._settings_btn.set_focus_on_click(False)
        self._settings_btn.set_tooltip_text(_("Settings"))
        self._settings_btn.connect("clicked", lambda _b: self._cb_open_settings())
        hdr.append(self._settings_btn)
        self._content_box.append(hdr)

        # 2. Hero Now Playing card
        self._hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._hero.add_css_class("erm-widget-hero")

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_hero_scroll)
        self._hero.add_controller(scroll)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._art_label = Gtk.Label(label="◉")
        self._art_label.add_css_class("erm-widget-art")
        self._art_label.set_valign(Gtk.Align.CENTER)
        top_row.append(self._art_label)

        meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        meta.set_hexpand(True)
        meta.set_valign(Gtk.Align.CENTER)

        badge_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._mode_badge = _plain_label(_("LIVE"), css=("erm-widget-badge",))
        badge_row.append(self._mode_badge)

        self._hero_eq = _WidgetEqualizer(playing=False, hex_color=self._green)
        self._hero_eq.set_visible(False)
        badge_row.append(self._hero_eq)

        self._secondary_lbl = _plain_label(
            _("Pick a favorite or search below"),
            css=("erm-muted",),
            ellipsize=True,
        )
        self._secondary_lbl.set_hexpand(True)
        badge_row.append(self._secondary_lbl)

        self._sleep_btn = Gtk.Button()
        self._sleep_btn.add_css_class("erm-widget-badge")
        self._sleep_btn.add_css_class("active")
        self._sleep_btn.set_focus_on_click(False)
        self._sleep_btn.set_tooltip_text(_("Cancel sleep timer"))
        self._sleep_btn.set_visible(False)
        self._sleep_btn.connect("clicked", lambda _b: self._cb_cancel_sleep())
        badge_row.append(self._sleep_btn)
        meta.append(badge_row)

        self._title_stack = Gtk.Stack()
        self._title_stack.set_hexpand(True)
        self._title_stack.set_halign(Gtk.Align.FILL)
        self._title_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._title_stack.set_transition_duration(180 if self._animations_active() else 0)
        self._title_a = _plain_label(_("Ready to listen"), css=("erm-station-name",), ellipsize=True)
        self._title_a.set_hexpand(True)
        self._title_b = _plain_label(_("Ready to listen"), css=("erm-station-name",), ellipsize=True)
        self._title_b.set_hexpand(True)
        self._title_stack.add_named(self._title_a, "a")
        self._title_stack.add_named(self._title_b, "b")
        self._title_toggle = False
        self._last_title_text = _("Ready to listen")

        title_btn = Gtk.Button()
        title_btn.add_css_class("flat")
        title_btn.set_focus_on_click(False)
        title_btn.set_hexpand(True)
        title_btn.set_halign(Gtk.Align.FILL)
        title_btn.set_child(self._title_stack)
        title_btn.set_tooltip_text(_("Click to copy"))
        title_btn.connect("clicked", lambda _b: self._cb_copy())
        meta.append(title_btn)

        self._error_lbl = _plain_label("", css=("erm-error-text",), ellipsize=True)
        self._error_lbl.set_visible(False)
        meta.append(self._error_lbl)
        top_row.append(meta)

        self._hero_fav_btn = Gtk.Button(label="☆")
        self._hero_fav_btn.add_css_class("erm-btn")
        self._hero_fav_btn.set_focus_on_click(False)
        self._hero_fav_btn.set_valign(Gtk.Align.CENTER)
        self._hero_fav_btn.set_tooltip_text(_("Add to favorites"))
        self._hero_fav_btn.connect("clicked", self._on_hero_favorite_clicked)
        top_row.append(self._hero_fav_btn)
        self._hero.append(top_row)

        # Transport row (centered cluster: Prev · Play/Pause · Next · Stop)
        ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl_row.add_css_class("erm-transport-group")
        ctrl_row.set_halign(Gtk.Align.CENTER)
        self._prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        self._prev_btn.add_css_class("erm-btn")
        self._prev_btn.set_focus_on_click(False)
        self._prev_btn.set_valign(Gtk.Align.CENTER)
        self._prev_btn.set_tooltip_text(_("Previous station"))
        self._prev_btn.connect("clicked", self._on_prev_clicked)
        ctrl_row.append(self._prev_btn)

        self._play_btn = Gtk.Button()
        self._play_btn.add_css_class("erm-widget-play-btn")
        self._play_btn.set_focus_on_click(False)
        self._play_btn.set_valign(Gtk.Align.CENTER)
        self._play_btn.set_tooltip_text(_("Play"))
        self._play_stack = Gtk.Stack()
        self._play_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._play_stack.set_transition_duration(150 if _animations_enabled() else 0)
        self._play_stack.add_named(Gtk.Label(label="▶"), "play")
        self._play_stack.add_named(Gtk.Label(label="⏸"), "pause")
        self._play_spinner = Gtk.Spinner()
        self._play_stack.add_named(self._play_spinner, "busy")
        self._play_btn.set_child(self._play_stack)
        self._play_btn.connect("clicked", lambda _b: self._on_play_clicked())
        ctrl_row.append(self._play_btn)

        self._next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self._next_btn.add_css_class("erm-btn")
        self._next_btn.set_focus_on_click(False)
        self._next_btn.set_valign(Gtk.Align.CENTER)
        self._next_btn.set_tooltip_text(_("Next station"))
        self._next_btn.connect("clicked", self._on_next_clicked)
        ctrl_row.append(self._next_btn)

        self._stop_btn = Gtk.Button(label="■")
        self._stop_btn.add_css_class("erm-btn")
        self._stop_btn.set_focus_on_click(False)
        self._stop_btn.set_valign(Gtk.Align.CENTER)
        self._stop_btn.set_tooltip_text(_("Stop"))
        self._stop_btn.connect("clicked", lambda _b: self._cb_stop())
        ctrl_row.append(self._stop_btn)
        self._hero.append(ctrl_row)

        # Dedicated Volume row below transport controls
        vol_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._mute_btn = Gtk.Button(label="󰕾")
        self._mute_btn.add_css_class("erm-btn")
        self._mute_btn.set_focus_on_click(False)
        self._mute_btn.set_valign(Gtk.Align.CENTER)
        self._mute_btn.set_tooltip_text(_("Mute"))
        self._mute_btn.connect("clicked", lambda _b: self._cb_mute())
        vol_row.append(self._mute_btn)

        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_hexpand(True)
        self._vol_scale.set_value(75)
        self._vol_scale.set_tooltip_text(_("Volume"))
        self._vol_scale.connect("value-changed", self._on_vol_changed)
        vol_row.append(self._vol_scale)
        self._hero.append(vol_row)

        # On-demand Seek row
        self._seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._seek_row.set_visible(False)
        self._pos_lbl = _plain_label("0:00", css=("erm-muted",))
        self._seek_row.append(self._pos_lbl)
        self._seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.set_tooltip_text(_("Playback position"))
        self._seek_scale.connect("change-value", self._on_seek_change_value)
        drag = Gtk.GestureClick.new()
        drag.connect("pressed", lambda _g, _n, _x, _y: self._set_dragging_seek(True))
        drag.connect("released", lambda _g, _n, _x, _y: self._finish_seek_drag())
        self._seek_scale.add_controller(drag)
        self._seek_row.append(self._seek_scale)
        self._dur_lbl = _plain_label("0:00", css=("erm-muted",))
        self._seek_row.append(self._dur_lbl)
        self._hero.append(self._seek_row)
        self._content_box.append(self._hero)

        # 2b. Tier 2: Quick Favorite Preset Strip (1-9)
        self._preset_scroll = Gtk.ScrolledWindow()
        self._preset_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._preset_scroll.set_child(self._preset_row)
        self._preset_scroll.set_visible(False)
        self._content_box.append(self._preset_scroll)

        # 3. Schedule Strip & Collapsible Inline Drawer
        self._sched_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._sched_box.add_css_class("erm-widget-sched-box")

        self._sched_strip_btn = Gtk.Button()
        self._sched_strip_btn.add_css_class("erm-widget-sched-strip")
        self._sched_strip_btn.set_focus_on_click(False)
        strip_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._sched_strip_icon = _plain_label("⏰")
        strip_inner.append(self._sched_strip_icon)
        self._sched_strip_text = _plain_label("", ellipsize=True)
        self._sched_strip_text.set_hexpand(True)
        strip_inner.append(self._sched_strip_text)
        self._sched_strip_meta = _plain_label("", css=("erm-muted",))
        strip_inner.append(self._sched_strip_meta)
        self._sched_strip_more = _plain_label("", css=("erm-widget-badge", "active"))
        self._sched_strip_more.set_visible(False)
        strip_inner.append(self._sched_strip_more)
        self._sched_strip_chev = _plain_label("▾", css=("erm-muted",))
        strip_inner.append(self._sched_strip_chev)
        self._sched_strip_btn.set_child(strip_inner)
        self._sched_strip_btn.connect("clicked", lambda _b: self._toggle_schedules_drawer())
        self._sched_box.append(self._sched_strip_btn)

        self._sched_revealer = Gtk.Revealer()
        self._sched_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._sched_revealer.set_transition_duration(
            200 if (self._animations_setting and _animations_enabled()) else 0
        )
        self._sched_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._sched_drawer.add_css_class("erm-widget-sched-drawer")
        self._sched_revealer.set_child(self._sched_drawer)
        self._sched_box.append(self._sched_revealer)
        self._sched_box.set_visible(False)
        self._content_box.append(self._sched_box)

        # 4. Search Bar
        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._search_row = search_row
        self._search_entry = Gtk.SearchEntry()
        guard_text_field(self._search_entry, max_length=160)
        self._search_entry.set_placeholder_text(_("Search favorites, stations & podcasts…"))
        self._search_entry.set_hexpand(True)
        self._search_entry.connect("search-changed", self._on_search_changed)
        self._search_entry.connect("activate", self._on_search_activate)
        search_row.append(self._search_entry)
        self._search_spinner = Gtk.Spinner()
        self._search_spinner.set_visible(False)
        search_row.append(self._search_spinner)
        self._content_box.append(search_row)

        # 5. Filter Chips
        self._chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._chip_buttons: dict[str, Gtk.Button] = {}
        for cid, label in (("all", _("All")), ("stations", _("Stations")), ("podcasts", _("Podcasts")), ("playlists", _("Playlists"))):
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-widget-chip")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, mode=cid: self._set_filter(mode))
            self._chip_buttons[cid] = btn
            self._chips_row.append(btn)
        self._content_box.append(self._chips_row)

        # 6. Dismissible Podcast Feed Error Banner
        self._pod_err_revealer = Gtk.Revealer()
        self._pod_err_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._pod_err_revealer.set_transition_duration(180 if _animations_enabled() else 0)
        err_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        err_box.add_css_class("erm-widget-error-banner")
        self._pod_err_lbl = _plain_label("", ellipsize=False, wrap=True, max_lines=2)
        self._pod_err_lbl.set_hexpand(True)
        err_box.append(self._pod_err_lbl)
        err_close = Gtk.Button(label="✕")
        err_close.add_css_class("flat")
        err_close.set_focus_on_click(False)
        err_close.set_tooltip_text(_("Dismiss"))
        err_close.connect("clicked", lambda _b: self._cb_dismiss_pod_err())
        err_box.append(err_close)
        self._pod_err_revealer.set_child(err_box)
        self._content_box.append(self._pod_err_revealer)

        # 7. Scrollable List
        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_vexpand(True)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._scroll.set_child(self._list_box)
        self._content_box.append(self._scroll)

        self._refresh_chips()

    # --- Public API ---

    @property
    def current_tier(self) -> str:
        return self._tier

    def _animations_active(self) -> bool:
        return self._animations_setting and _animations_enabled()

    def set_animations_enabled(self, enabled: bool) -> None:
        self._animations_setting = bool(enabled)
        active = self._animations_active()
        if active:
            self.remove_css_class("no-anim")
        else:
            self.add_css_class("no-anim")
        self._header_dot.set_animations_enabled(self._animations_setting)
        self._strip_dot.set_animations_enabled(self._animations_setting)
        self._hero_eq.set_animations_enabled(self._animations_setting)
        self._strip_eq.set_animations_enabled(self._animations_setting)
        for eq in self._row_equalizers:
            eq.set_animations_enabled(self._animations_setting)
        self._title_stack.set_transition_duration(180 if active else 0)
        self._play_stack.set_transition_duration(150 if active else 0)
        self._strip_play_stack.set_transition_duration(150 if active else 0)
        self._sched_revealer.set_transition_duration(200 if active else 0)
        self._pod_err_revealer.set_transition_duration(180 if active else 0)
        self._bg_canvas.set_animations_enabled(self._animations_setting)

    def set_background_style(self, style: str) -> None:
        self._background_style = style
        self._bg_canvas.set_style(style)

    def set_background_color(self, palette: str) -> None:
        self._background_color = palette
        self._bg_canvas.set_color_palette(palette)

    def _on_strip_width(self, width: int) -> None:
        if width <= 0:
            return
        self._strip_vol_btn.set_visible(width >= 360)
        self._strip_prev_btn.set_visible(width >= 330)
        self._strip_next_btn.set_visible(width >= 330)
        self._strip_snap_btn.set_visible(width >= 290)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        Gtk.Box.do_size_allocate(self, width, height, baseline)
        if height > 0:
            self._last_alloc_height = height
            cur = self._tier if self._tier_resolved else None
            target = tier_for_height(height, current_tier=cur)
            self._pending_tier = target
            if (not self._tier_resolved or target != self._tier) and self._pending_tier_id == 0:
                self._pending_tier_id = GLib.idle_add(self._apply_pending_tier)

    def _apply_pending_tier(self) -> bool:
        self._pending_tier_id = 0
        target = getattr(self, "_pending_tier", self._tier)
        self._apply_tier(target)
        return False

    def set_viewport_height(self, height: int) -> None:
        if height > 0:
            self._last_alloc_height = height
            cur = self._tier if self._tier_resolved else None
            self._apply_tier(tier_for_height(height, current_tier=cur))

    def _apply_tier(self, tier: str) -> None:
        if tier not in (TIER_STRIP, TIER_CARD, TIER_DRAWER):
            tier = TIER_DRAWER
        self._tier = tier
        self._tier_resolved = True
        is_strip = tier == TIER_STRIP
        is_card = tier == TIER_CARD
        is_drawer = tier == TIER_DRAWER

        self._strip_watcher.set_visible(is_strip)
        self._strip_bar.set_visible(is_strip)
        self._header_box.set_visible(not is_strip)
        self._hero.set_visible(not is_strip)
        self._preset_scroll.set_visible(
            is_card and (bool(self._fav_stations) or bool(self._streaming_favorites))
        )
        self._sched_header_btn.set_visible(is_drawer)
        for w in (self._search_row, self._chips_row, self._pod_err_revealer, self._scroll):
            w.set_visible(is_drawer)
        if is_drawer:
            self._chips_row.set_visible(not self._query.strip())
            self._update_schedules_ui()
        else:
            self._sched_box.set_visible(False)

    def _on_snap_clicked(self, _btn: Gtk.Button) -> None:
        cur_h = self._last_alloc_height or self.get_height()
        if cur_h <= 0:
            cur_h = 520 if self._tier == TIER_DRAWER else (320 if self._tier == TIER_CARD else 120)
        w, h = next_snap_size(cur_h, current_tier=self._tier)
        if self._cb_snap_size is not None:
            self._cb_snap_size(w, h)

    def apply_theme(
        self,
        *,
        accent: str,
        green: str,
        red: str,
        bg: str | None = None,
        fg: str | None = None,
    ) -> None:
        self._accent = accent
        self._green = green
        self._red = red
        if bg is not None:
            self._bg_color = bg
        if fg is not None:
            self._fg_color = fg
        self._bg_canvas.set_colors(accent=self._accent, bg=self._bg_color, fg=self._fg_color, green=self._green)
        self._update_hero()
        self._rebuild_list()

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        self._bg_canvas.set_window_visible(self._window_visible)
        self._header_dot.set_window_visible(self._window_visible)
        self._strip_dot.set_window_visible(self._window_visible)
        self._hero_eq.set_window_visible(self._window_visible)
        self._strip_eq.set_window_visible(self._window_visible)
        for eq in self._row_equalizers:
            eq.set_window_visible(self._window_visible)

    def focus_search(self) -> None:
        self._search_entry.grab_focus()

    def is_search_focused(self) -> bool:
        focus_w = self._search_entry.get_root()
        if focus_w is None:
            return False
        cur = focus_w.get_focus()
        if cur is None:
            return False
        return cur is self._search_entry or cur.is_ancestor(self._search_entry)

    def get_search_query(self) -> str:
        return self._query

    def clear_search(self) -> None:
        self._suppress_search = True
        self._search_entry.set_text("")
        self._suppress_search = False
        self._query = ""
        self._chips_row.set_visible(True)
        self._cb_search_changed("")
        self._rebuild_list()

    def set_state(
        self,
        *,
        snapshot: PlaybackSnapshot,
        fav_stations: list[RadioStation],
        dir_stations: list[RadioStation],
        podcast_store: PodcastStore,
        podcast_results: list[PodcastShow],
        selected_podcast: PodcastShow | None,
        selected_episodes: list[AudioContribution],
        loading_podcast_id: str | None,
        podcast_feed_loading: bool,
        podcast_feed_error: str | None,
        searching: bool,
        schedule_book: ScheduleDoc,
        schedule_timer_failed: bool,
        sleep_seconds_left: int,
        streaming_now: dict[str, Any] | None = None,
        streaming_favorites: list[StreamingItem] | None = None,
    ) -> None:
        self._snap = snapshot
        self._fav_stations = list(fav_stations)
        self._dir_stations = list(dir_stations)
        self._podcast_store = podcast_store
        self._podcast_results = list(podcast_results)
        self._selected_podcast = selected_podcast
        self._selected_episodes = list(selected_episodes)
        self._loading_podcast_id = loading_podcast_id
        self._podcast_feed_loading = podcast_feed_loading
        self._podcast_feed_error = podcast_feed_error
        self._searching = searching
        self._schedule_book = schedule_book
        self._schedule_timer_failed = schedule_timer_failed
        self._sleep_seconds_left = sleep_seconds_left
        if streaming_now is not None:
            self._streaming_now = dict(streaming_now) if streaming_now else None
        if streaming_favorites is not None:
            self._streaming_favorites = list(streaming_favorites)

        self._search_spinner.set_visible(searching)
        if searching:
            self._search_spinner.start()
        else:
            self._search_spinner.stop()

        if podcast_feed_error:
            self._pod_err_lbl.set_text(podcast_feed_error)
            self._pod_err_revealer.set_reveal_child(True)
        else:
            self._pod_err_revealer.set_reveal_child(False)

        self._update_hero()
        self._update_preset_strip()
        self._update_schedules_ui()
        self._refresh_chips()
        self._rebuild_list()

    # --- Handlers ---

    def _on_hero_scroll(self, _ctrl, _dx: float, dy: float) -> bool:
        if dy == 0:
            return False
        step = -5 if dy > 0 else 5
        if self._snap.muted:
            if step < 0:
                return True
            self._cb_mute()
            nxt = max(0, min(100, int(self._snap.volume or step)))
            self._cb_vol(nxt)
        else:
            nxt = max(0, min(100, int(self._snap.volume) + step))
            self._cb_vol(nxt)
        return True

    def _on_vol_changed(self, scale: Gtk.Scale) -> None:
        if self._suppress_vol:
            return
        val = int(round(scale.get_value()))
        if self._snap.muted and val > 0:
            self._cb_mute()
        self._cb_vol(val)

    def _set_dragging_seek(self, dragging: bool) -> None:
        self._dragging_seek = dragging

    def _on_seek_change_value(self, _scale: Gtk.Scale, _scroll_type, value: float) -> bool:
        dur = float(getattr(self._snap, "duration_sec", 0.0) or 0.0)
        if dur <= 0:
            return True
        clamped = max(0.0, min(dur, float(value)))
        txt = format_duration(clamped)
        self._pos_lbl.set_text(txt)
        self._strip_pos_lbl.set_text(txt)
        self._pending_seek_sec = clamped
        if not self._dragging_seek:
            if self._seek_commit_timer != 0:
                GLib.source_remove(self._seek_commit_timer)
            self._seek_commit_timer = GLib.timeout_add(160, self._commit_pending_seek)
        return False

    def _finish_seek_drag(self) -> None:
        self._dragging_seek = False
        self._commit_pending_seek()

    def _commit_pending_seek(self) -> bool:
        self._seek_commit_timer = 0
        val = self._pending_seek_sec
        self._pending_seek_sec = None
        if val is not None:
            self._cb_seek(val)
        return False

    def set_streaming_state(
        self,
        *,
        streaming_now: dict[str, Any] | None = None,
        streaming_favorites: list[StreamingItem] | None = None,
    ) -> None:
        self._streaming_now = dict(streaming_now) if streaming_now else None
        if streaming_favorites is not None:
            self._streaming_favorites = list(streaming_favorites)
        self._update_hero()
        if streaming_favorites is not None:
            self._refresh_chips()
            self._update_preset_strip()
            self._rebuild_list()

    def _is_streaming_hero_active(self) -> bool:
        has_local_active = self._snap.status in ("playing", "connecting", "buffering")
        has_streaming = bool(self._streaming_now and self._streaming_now.get("title"))
        if has_local_active or not has_streaming:
            return False
        if bool(self._streaming_now and self._streaming_now.get("playing")):
            return True
        return self._snap.station is None and not self._snap.is_on_demand

    def _on_play_clicked(self) -> None:
        if self._is_streaming_hero_active() and self._cb_streaming_play_pause is not None:
            self._cb_streaming_play_pause()
        else:
            self._cb_toggle_play()

    def _on_prev_clicked(self, _btn: Gtk.Button) -> None:
        if self._is_streaming_hero_active() and self._cb_streaming_prev is not None:
            self._cb_streaming_prev()
        elif self._snap.is_on_demand:
            self._cb_seek_rel(-15.0)
        else:
            self._cb_prev()

    def _on_next_clicked(self, _btn: Gtk.Button) -> None:
        if self._is_streaming_hero_active() and self._cb_streaming_next is not None:
            self._cb_streaming_next()
        elif self._snap.is_on_demand:
            self._cb_seek_rel(30.0)
        elif self._is_streaming_hero_active() and self._cb_streaming_next is not None:
            self._cb_streaming_next()
        else:
            self._cb_next()

    def _on_hero_favorite_clicked(self, _btn: Gtk.Button) -> None:
        if self._snap.is_on_demand:
            show = self._find_playing_podcast_show()
            if show is not None:
                self._cb_toggle_fav_pod(show)
        elif self._snap.station is not None:
            self._cb_toggle_fav_station(self._snap.station)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        if self._suppress_search:
            return
        q = entry.get_text()
        self._query = q
        self._chips_row.set_visible(not q.strip())
        self._cb_search_changed(q)
        self._rebuild_list()

    def _on_search_activate(self, entry: Gtk.SearchEntry) -> None:
        q = entry.get_text().strip()
        if q:
            self._cb_search_submit(q)

    def _set_filter(self, mode: str) -> None:
        self._filter = mode
        self._refresh_chips()
        self._rebuild_list()

    def _toggle_schedules_drawer(self) -> None:
        self._schedules_expanded = not self._schedules_expanded
        self._update_schedules_ui()

    def _toggle_podcast_expand(self, show: PodcastShow) -> None:
        if self._expanded_podcast_id == show.id:
            self._expanded_podcast_id = None
            self._rebuild_list()
            return
        self._expanded_podcast_id = show.id
        self._cb_expand_pod(show)
        self._rebuild_list()

    # --- Helpers ---

    def _matches_show(self, show: PodcastShow, contrib: AudioContribution) -> bool:
        st = show.title.strip().lower()
        if not st:
            return False
        cs = (contrib.show_title or "").strip().lower()
        cb = (contrib.broadcaster or "").strip().lower()
        return (cs != "" and cs == st) or (cb != "" and cb == st)

    def _progress_matches_show(self, show: PodcastShow, prog: PodcastProgress) -> bool:
        st = show.title.strip().lower()
        if not st:
            return False
        ps = (prog.show_title or "").strip().lower()
        pb = (prog.broadcaster or "").strip().lower()
        return (ps != "" and ps == st) or (pb != "" and pb == st)

    def _find_playing_podcast_show(self) -> PodcastShow | None:
        contrib = self._snap.contribution
        if contrib is None or self._podcast_store is None:
            return None
        candidates: list[PodcastShow] = [
            *self._podcast_store.favorites,
            *self._podcast_store.subscriptions,
        ]
        if self._selected_podcast is not None:
            candidates.append(self._selected_podcast)
        candidates.extend(self._podcast_results)
        for show in candidates:
            if self._matches_show(show, contrib):
                return show
        return None

    def _latest_resumable_for_show(self, show: PodcastShow) -> PodcastProgress | None:
        if self._podcast_store is None:
            return None
        for prog in self._podcast_store.resumable_entries(limit=30):
            if self._progress_matches_show(show, prog):
                return prog
        return None

    def _deduped_subscribed(self) -> list[PodcastShow]:
        if self._podcast_store is None:
            return []
        fav_ids = {p.id for p in self._podcast_store.favorites}
        return [s for s in self._podcast_store.subscriptions if s.id not in fav_ids]

    def _next_schedules_by_station(self) -> dict[str, ScheduleEntry]:
        now = int(time.time())
        result: dict[str, ScheduleEntry] = {}
        pending = sorted(
            [e for e in self._schedule_book.entries if e.enabled and e.next_fire_epoch > now],
            key=lambda e: e.next_fire_epoch,
        )
        for entry in pending:
            result.setdefault(entry.station.uuid, entry)
        return result

    def _format_remaining(self, prog: PodcastProgress) -> str:
        if prog.duration_sec > prog.position_sec and prog.duration_sec > 0:
            return _("{0} left").format(format_duration(prog.duration_sec - prog.position_sec))
        return format_duration(prog.position_sec)

    # --- UI updates ---

    def _set_hero_title(self, text: str) -> None:
        if text == self._last_title_text:
            return
        self._last_title_text = text
        self._title_stack.set_transition_duration(180 if self._animations_active() else 0)
        self._title_toggle = not self._title_toggle
        if self._title_toggle:
            self._title_b.set_text(text)
            self._title_stack.set_visible_child_name("b")
        else:
            self._title_a.set_text(text)
            self._title_stack.set_visible_child_name("a")

    def _update_hero(self) -> None:
        snap = self._snap
        st = snap.station
        contrib = snap.contribution
        is_od = bool(snap.is_on_demand)
        is_stream_now = self._is_streaming_hero_active()
        stream_playing = bool(is_stream_now and self._streaming_now and self._streaming_now.get("playing"))
        is_playing = snap.status == "playing" or stream_playing
        is_busy = snap.status in ("connecting", "buffering")
        is_paused = snap.status == "paused" or (is_stream_now and not stream_playing)
        is_err = snap.status == "error"
        active = is_playing or is_busy

        dot_color = self._red if is_err else (self._green if active else self._accent)
        self._header_dot.set_state(active=active, hex_color=dot_color)
        self._strip_dot.set_state(active=active, hex_color=dot_color)

        for box in (self._hero, self._strip_bar):
            if active:
                box.add_css_class("active")
            else:
                box.remove_css_class("active")
            if is_err:
                box.add_css_class("error")
            else:
                box.remove_css_class("error")

        if is_stream_now and self._streaming_now is not None:
            prov = str(self._streaming_now.get("provider") or "mpris").replace("_", " ").upper()
            self._art_label.set_text("🎵")
            self._strip_art.set_text("🎵")
            primary = str(self._streaming_now.get("title") or _("Music"))
            secondary = str(self._streaming_now.get("artist") or prov)
            self._mode_badge.set_text(prov)
            self._prev_btn.set_tooltip_text(_("Previous track"))
            self._next_btn.set_tooltip_text(_("Next track"))
            self._strip_prev_btn.set_tooltip_text(_("Previous track"))
            self._strip_next_btn.set_tooltip_text(_("Next track"))
        elif is_od:
            self._art_label.set_text("󰍬")
            self._strip_art.set_text("󰍬")
            primary = contrib.title if contrib else (st.display_name if st else _("Podcast"))
            secondary = (contrib.show_title or contrib.broadcaster) if contrib else ""
            self._mode_badge.set_text(_("PODCAST"))
            self._prev_btn.set_tooltip_text(_("Back 15s"))
            self._next_btn.set_tooltip_text(_("Forward 30s"))
            self._strip_prev_btn.set_tooltip_text(_("Back 15s"))
            self._strip_next_btn.set_tooltip_text(_("Forward 30s"))
        else:
            art_glyph = "󰐹" if st is not None else "♪"
            self._art_label.set_text(art_glyph)
            self._strip_art.set_text(art_glyph)
            primary = snap.stream_title or (st.display_name if st else _("Ready to listen"))
            secondary = st.display_name if st else _("Pick a favorite or search below")
            self._mode_badge.set_text(_("LIVE"))
            self._prev_btn.set_tooltip_text(_("Previous station"))
            self._next_btn.set_tooltip_text(_("Next station"))
            self._strip_prev_btn.set_tooltip_text(_("Previous station"))
            self._strip_next_btn.set_tooltip_text(_("Next station"))

        if active:
            self._art_label.add_css_class("active")
            self._strip_art.add_css_class("active")
            self._mode_badge.add_css_class("active")
        else:
            self._art_label.remove_css_class("active")
            self._strip_art.remove_css_class("active")
            self._mode_badge.remove_css_class("active")

        self._hero_eq.set_visible(is_playing)
        self._hero_eq.set_state(playing=is_playing, hex_color=self._accent)
        self._strip_eq.set_visible(is_playing)
        self._strip_eq.set_state(playing=is_playing, hex_color=self._accent)
        self._secondary_lbl.set_text(secondary)
        self._strip_title.set_text(primary)
        self._strip_sub.set_text(snap.error_message if (is_err and snap.error_message) else secondary)
        self._set_hero_title(primary)

        if self._sleep_seconds_left > 0:
            self._sleep_btn.set_label(f"⏱ {format_duration(self._sleep_seconds_left)}")
            self._sleep_btn.set_visible(True)
        else:
            self._sleep_btn.set_visible(False)

        if is_err and snap.error_message:
            self._error_lbl.set_text(snap.error_message)
            self._error_lbl.set_visible(True)
        else:
            self._error_lbl.set_visible(False)

        # Favorite button
        if is_stream_now and self._streaming_now is not None:
            self._hero_fav_btn.set_visible(False)
        elif is_od:
            pod_show = self._find_playing_podcast_show()
            if pod_show is not None and self._podcast_store is not None:
                is_fav = self._podcast_store.is_favorite(pod_show.id)
                self._hero_fav_btn.set_label("★" if is_fav else "☆")
                self._hero_fav_btn.set_tooltip_text(
                    _("Remove {0} from favorites").format(pod_show.title)
                    if is_fav
                    else _("Add {0} to favorites").format(pod_show.title)
                )
                self._hero_fav_btn.set_visible(True)
            else:
                self._hero_fav_btn.set_visible(False)
        elif st is not None:
            is_fav = any(f.uuid == st.uuid for f in self._fav_stations)
            self._hero_fav_btn.set_label("★" if is_fav else "☆")
            self._hero_fav_btn.set_tooltip_text(
                _("Remove {0} from favorites").format(st.display_name)
                if is_fav
                else _("Add {0} to favorites").format(st.display_name)
            )
            self._hero_fav_btn.set_visible(True)
        else:
            self._hero_fav_btn.set_visible(False)

        # Play/Pause/Spinner
        dur_ms = 150 if self._animations_active() else 0
        self._play_stack.set_transition_duration(dur_ms)
        self._strip_play_stack.set_transition_duration(dur_ms)
        if is_busy:
            self._play_stack.set_visible_child_name("busy")
            self._strip_play_stack.set_visible_child_name("busy")
            self._play_spinner.start()
            self._strip_play_spinner.start()
            self._play_btn.set_tooltip_text(_("Connecting…"))
            self._strip_play_btn.set_tooltip_text(_("Connecting…"))
        else:
            self._play_spinner.stop()
            self._strip_play_spinner.stop()
            page_name = "pause" if is_playing else "play"
            tip = _("Pause") if is_playing else _("Play")
            self._play_stack.set_visible_child_name(page_name)
            self._strip_play_stack.set_visible_child_name(page_name)
            self._play_btn.set_tooltip_text(tip)
            self._strip_play_btn.set_tooltip_text(tip)

        can_play = (
            st is not None
            or contrib is not None
            or is_stream_now
            or bool(self._fav_stations)
            or bool(self._streaming_favorites)
            or (self._podcast_store is not None and (bool(self._podcast_store.favorites) or bool(self._podcast_store.resumable_entries(1))))
        )
        self._play_btn.set_sensitive(can_play)
        self._strip_play_btn.set_sensitive(can_play)
        self._stop_btn.set_sensitive((not is_stream_now) and (active or is_paused))

        # Volume
        vol_icon = "󰖁" if (snap.muted or snap.volume == 0) else "󰕾"
        mute_tip = _("Unmute") if snap.muted else _("Mute")
        self._mute_btn.set_label(vol_icon)
        self._mute_btn.set_tooltip_text(mute_tip)
        self._strip_vol_btn.set_label(vol_icon)
        self._strip_mute_btn.set_label(vol_icon)
        self._strip_mute_btn.set_tooltip_text(mute_tip)
        vol_val = 0 if snap.muted else max(0, min(100, snap.volume))
        self._suppress_vol = True
        self._vol_scale.set_value(vol_val)
        self._strip_vol_scale.set_value(vol_val)
        self._suppress_vol = False

        # Seek row
        dur = float(getattr(snap, "duration_sec", 0.0) or 0.0)
        pos = float(getattr(snap, "position_sec", 0.0) or 0.0)
        if not is_stream_now and is_od and dur > 0:
            self._seek_row.set_visible(True)
            self._strip_seek_row.set_visible(True)
            self._strip_sub_row.set_visible(False)
            if not self._dragging_seek and self._pending_seek_sec is None:
                self._suppress_seek = True
                self._seek_scale.set_range(0, dur)
                self._seek_scale.set_value(max(0.0, min(dur, pos)))
                self._strip_seek.set_range(0, dur)
                self._strip_seek.set_value(max(0.0, min(dur, pos)))
                self._suppress_seek = False
                pos_txt = format_duration(pos)
                self._pos_lbl.set_text(pos_txt)
                self._strip_pos_lbl.set_text(pos_txt)
            dur_txt = format_duration(dur)
            self._dur_lbl.set_text(dur_txt)
            self._strip_dur_lbl.set_text(dur_txt)
        else:
            self._seek_row.set_visible(False)
            self._strip_seek_row.set_visible(False)
            self._strip_sub_row.set_visible(True)

    def _update_preset_strip(self) -> None:
        _clear_box(self._preset_row)
        favs = self._fav_stations[:9]
        s_favs = self._streaming_favorites[: max(0, 9 - len(favs))]
        if not favs and not s_favs:
            self._preset_scroll.set_visible(False)
            return
        active_uuid = self._snap.station.uuid if (self._snap.station is not None and not self._snap.is_on_demand) else ""
        for idx, st in enumerate(favs, start=1):
            btn = Gtk.Button()
            btn.add_css_class("erm-widget-preset")
            if st.uuid == active_uuid and self._snap.status in ("playing", "connecting", "buffering"):
                btn.add_css_class("active")
            btn.set_focus_on_click(False)
            lbl = _plain_label(f"{idx} · {st.display_name}", ellipsize=True)
            lbl.set_max_width_chars(14)
            btn.set_child(lbl)
            btn.set_tooltip_text(st.display_name)
            btn.connect("clicked", lambda _b, station=st: self._cb_play_station(station))
            self._preset_row.append(btn)
        for s in s_favs:
            btn = Gtk.Button()
            btn.add_css_class("erm-widget-preset")
            btn.set_focus_on_click(False)
            lbl = _plain_label(f"♪ {s.title}", ellipsize=True)
            lbl.set_max_width_chars(14)
            btn.set_child(lbl)
            btn.set_tooltip_text(f"{s.provider} · {s.title}")
            btn.connect(
                "clicked",
                lambda _b, item=s: self._cb_play_streaming(item)
                if self._cb_play_streaming is not None
                else None,
            )
            self._preset_row.append(btn)
        self._preset_scroll.set_visible(self._tier == TIER_CARD)

    def _update_schedules_ui(self) -> None:
        book = self._schedule_book
        now = int(time.time())
        tz = local_zone()
        entries = list(book.entries)
        paused = bool(book.paused)
        pending = sorted(
            [e for e in entries if e.enabled and e.next_fire_epoch > now],
            key=lambda e: e.next_fire_epoch,
        )
        next_entry = None if paused or not pending else pending[0]

        # Header schedule pill
        if self._schedule_timer_failed:
            self._sched_header_btn.set_label("󰥔 !")
            self._sched_header_btn.set_tooltip_text(_("Schedule timer unavailable"))
        elif paused and entries:
            self._sched_header_btn.set_label("󰥔 ⏸")
            self._sched_header_btn.set_tooltip_text(_("Schedules paused"))
        elif next_entry is not None:
            self._sched_header_btn.set_label(f"󰥔 {format_time(next_entry.next_fire_epoch, tz)}")
            self._sched_header_btn.set_tooltip_text(
                f"{_('Next schedule')}: {format_time(next_entry.next_fire_epoch, tz)} · {next_entry.station.display_name}"
            )
        else:
            self._sched_header_btn.set_label("󰥔")
            self._sched_header_btn.set_tooltip_text(_("Schedule"))

        # Strip + drawer visibility
        show_box = bool(entries) or self._schedules_expanded
        self._sched_box.set_visible(show_box and self._tier == TIER_DRAWER)
        if not show_box:
            return
        if self._schedule_timer_failed:
            self._sched_box.add_css_class("warn")
        else:
            self._sched_box.remove_css_class("warn")

        if paused and entries:
            self._sched_strip_icon.set_text("⏸")
            self._sched_strip_text.set_text(_("Schedules paused"))
            self._sched_strip_meta.set_text(str(len(entries)))
            self._sched_strip_more.set_visible(False)
        elif next_entry is not None:
            self._sched_strip_icon.set_text("󰥔")
            summary = f"{format_time(next_entry.next_fire_epoch, tz)} · {next_entry.station.display_name}"
            if next_entry.label:
                summary = f"{summary} · {next_entry.label}"
            self._sched_strip_text.set_text(summary)
            self._sched_strip_meta.set_text(format_relative(next_entry.next_fire_epoch - now))
            if len(pending) > 1:
                self._sched_strip_more.set_text(f"+{len(pending) - 1}")
                self._sched_strip_more.set_visible(True)
            else:
                self._sched_strip_more.set_visible(False)
        elif entries:
            self._sched_strip_icon.set_text("⏰")
            self._sched_strip_text.set_text(_("No upcoming schedules"))
            self._sched_strip_meta.set_text(str(len(entries)))
            self._sched_strip_more.set_visible(False)
        else:
            self._sched_strip_icon.set_text("⏰")
            self._sched_strip_text.set_text(_("No scheduled starts yet"))
            self._sched_strip_meta.set_text("")
            self._sched_strip_more.set_visible(False)

        self._sched_strip_chev.set_text("▴" if self._schedules_expanded else "▾")
        self._sched_revealer.set_transition_duration(
            200 if (self._animations_setting and _animations_enabled()) else 0
        )
        self._sched_revealer.set_reveal_child(self._schedules_expanded)

        if not self._schedules_expanded:
            return
        _clear_box(self._sched_drawer)
        if self._schedule_timer_failed:
            warn = _plain_label(
                _("The system timer for scheduled starts could not be set up: starts happen only while Audio Atlas is running."),
                css=("erm-error-text",),
                wrap=True,
            )
            self._sched_drawer.append(warn)

        ordered = sorted(
            entries,
            key=lambda e: (0 if (e.enabled and e.next_fire_epoch > now) else 1, e.next_fire_epoch or 0),
        )
        if not ordered:
            empty = _plain_label(
                _('Use "Schedule start…" in a station menu or the Add start button.'),
                css=("erm-muted",),
                wrap=True,
            )
            self._sched_drawer.append(empty)
        else:
            for e in ordered[:5]:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                text_col.set_hexpand(True)
                name = f"{e.station.display_name} · {e.label}" if e.label else e.station.display_name
                text_col.append(_plain_label(name, css=("erm-station-name",), ellipsize=True))
                parts: list[str] = []
                if e.next_fire_epoch > 0:
                    parts.append(format_when(e.next_fire_epoch, tz))
                elif e.recurrence.kind == "once" and e.recurrence.start_at > 0:
                    parts.append(format_when(e.recurrence.start_at, tz))
                if e.recurrence.kind != "once":
                    parts.append(f"{repeat_label(e.recurrence)} {e.recurrence.local_time}")
                if e.duration_min > 0:
                    parts.append(duration_label(e.duration_min))
                text_col.append(_plain_label(" · ".join(parts), css=("erm-muted",), ellipsize=True))
                row.append(text_col)

                sw = Gtk.Switch()
                sw.set_valign(Gtk.Align.CENTER)
                sw.set_active(bool(e.enabled))
                past_once = e.recurrence.kind == "once" and e.recurrence.start_at <= now
                if past_once and not e.enabled:
                    sw.set_sensitive(False)
                sw.connect("state-set", lambda _s, state, eid=e.id: (self._cb_sched_enabled(eid, state), False)[1])
                row.append(sw)
                self._sched_drawer.append(row)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if entries:
            pause_btn = Gtk.Button(label=_("Resume") if paused else _("Pause all"))
            pause_btn.add_css_class("erm-btn")
            pause_btn.set_focus_on_click(False)
            pause_btn.connect("clicked", lambda _b: self._cb_sched_paused(not paused))
            actions.append(pause_btn)
        add_btn = Gtk.Button(label=_("Add"))
        add_btn.add_css_class("erm-btn")
        add_btn.set_focus_on_click(False)
        add_btn.connect("clicked", lambda _b: self._cb_add_schedule())
        actions.append(add_btn)
        manage_btn = Gtk.Button(label=_("Manage"))
        manage_btn.add_css_class("erm-btn")
        manage_btn.set_focus_on_click(False)
        manage_btn.connect("clicked", lambda _b: self._cb_open_schedule())
        actions.append(manage_btn)
        self._sched_drawer.append(actions)

    def _refresh_chips(self) -> None:
        st_count = len(self._fav_stations)
        fav_pod_count = len(self._podcast_store.favorites) if self._podcast_store else 0
        extra_subs = len(self._deduped_subscribed())
        stream_count = len(self._streaming_favorites)
        labels = {
            "all": f"{_('All')} ({st_count + fav_pod_count + stream_count})",
            "stations": f"{_('Stations')} ({st_count})",
            "podcasts": f"{_('Podcasts')} ({fav_pod_count + extra_subs})",
            "playlists": f"{_('Playlists')} ({len(self._playlists)})",
        }
        for cid, btn in self._chip_buttons.items():
            btn.set_label(labels[cid])
            if cid == "playlists":
                btn.set_visible(bool(self._playlists))
            if cid == self._filter:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

    def _add_section_header(self, text: str) -> None:
        lbl = _plain_label(text.upper(), css=("erm-section-title",))
        lbl.set_margin_top(6)
        lbl.set_margin_bottom(2)
        self._list_box.append(lbl)

    def set_playlists(
        self,
        playlists: list[AudioPlaylist],
        active_playlist_id: str | None = None,
    ) -> None:
        self._playlists = list(playlists)
        self._active_playlist_id = active_playlist_id
        if "playlists" in self._chip_buttons:
            self._chip_buttons["playlists"].set_visible(bool(self._playlists))
        if self._filter == "playlists" and not self._playlists:
            self._filter = "all"
        self._rebuild_list()

    def _build_playlist_row(self, pl: AudioPlaylist) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("erm-widget-row")
        if self._active_playlist_id == pl.id:
            row.add_css_class("active")
        meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        meta.set_hexpand(True)
        meta.append(_plain_label(pl.name, css=("erm-station-name",)))
        meta.append(_plain_label(_("{0} items").format(len(pl.items)), css=("erm-station-meta",)))
        row.append(meta)
        play_btn = Gtk.Button(label="▶")
        play_btn.add_css_class("erm-btn")
        play_btn.set_focus_on_click(False)
        play_btn.set_sensitive(bool(pl.items) and self._cb_play_playlist is not None)
        play_btn.connect("clicked", lambda _b, pid=pl.id: self._cb_play_playlist(pid) if self._cb_play_playlist else None)
        row.append(play_btn)
        return row

    def _rebuild_list(self) -> None:
        for eq in self._row_equalizers:
            eq._stop_tick()
        self._row_equalizers.clear()
        _clear_box(self._list_box)

        q = self._query.strip().lower()
        sched_by_station = self._next_schedules_by_station()
        paused = bool(self._schedule_book.paused)
        tz = local_zone()

        if q:
            fav_hits = [s for s in self._fav_stations if q in s.search_index]
            fav_pod_hits = [
                p
                for p in (self._podcast_store.favorites if self._podcast_store else [])
                if q in p.title.lower() or q in p.author.lower()
            ]
            stream_hits = [
                m
                for m in self._streaming_favorites
                if q in m.title.lower() or q in m.subtitle.lower() or q in m.provider.lower()
            ]
            fav_ids = {s.uuid for s in fav_hits}
            fav_pod_ids = {p.id for p in fav_pod_hits}
            dir_hits = [s for s in self._dir_stations if s.uuid not in fav_ids][:30]
            pod_hits = [p for p in self._podcast_results if p.id not in fav_pod_ids][:15]

            if not (fav_hits or fav_pod_hits or stream_hits or dir_hits or pod_hits):
                msg = _("Searching…") if self._searching else _("No matching stations or podcasts. Press Enter to search online.")
                empty = _plain_label(msg, css=("erm-muted",), xalign=0.5, wrap=True)
                empty.set_margin_top(24)
                self._list_box.append(empty)
                return

            if fav_hits or fav_pod_hits or stream_hits:
                self._add_section_header(_("Favorites"))
                for st in fav_hits:
                    self._list_box.append(self._build_station_row(st, slot=None, sched=sched_by_station.get(st.uuid), sched_paused=paused, tz=tz))
                for show in fav_pod_hits:
                    self._list_box.append(self._build_podcast_section(show))
                for m_item in stream_hits:
                    self._list_box.append(self._build_streaming_row(m_item))
            if dir_hits:
                self._add_section_header(_("Stations"))
                for st in dir_hits:
                    self._list_box.append(self._build_station_row(st, slot=None, sched=sched_by_station.get(st.uuid), sched_paused=paused, tz=tz))
            if pod_hits:
                self._add_section_header(_("Podcasts"))
                for show in pod_hits:
                    self._list_box.append(self._build_podcast_section(show))
            return

        stations = [] if self._filter in ("podcasts", "playlists") else self._fav_stations
        fav_pods = [] if (self._filter in ("stations", "playlists") or self._podcast_store is None) else self._podcast_store.favorites
        stream_favs = [] if self._filter in ("stations", "podcasts", "playlists") else self._streaming_favorites
        playlists = self._playlists if self._filter in ("all", "playlists") else []
        extra_subs = self._deduped_subscribed() if self._filter == "podcasts" else []
        resumable = [] if (self._filter in ("stations", "playlists") or self._podcast_store is None) else self._podcast_store.resumable_entries(limit=4)

        if not (stations or fav_pods or stream_favs or playlists or extra_subs or resumable):
            title_txt = (
                _("No favorite stations yet")
                if self._filter == "stations"
                else (_("No favorite podcasts yet") if self._filter == "podcasts" else (_("No playlists yet") if self._filter == "playlists" else _("No favorites yet")))
            )
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.set_margin_top(28)
            box.set_halign(Gtk.Align.CENTER)
            box.append(_plain_label(title_txt, css=("erm-station-name",), xalign=0.5))
            box.append(_plain_label(_("Search above or star stations and podcasts in Full app."), css=("erm-muted",), xalign=0.5, wrap=True))
            self._list_box.append(box)
            return

        if playlists:
            self._add_section_header(_("Playlists"))
            for pl in playlists:
                self._list_box.append(self._build_playlist_row(pl))
        if resumable:
            self._add_section_header(_("Continue listening"))
            for prog in resumable:
                row = self._build_resumable_row(prog)
                if row is not None:
                    self._list_box.append(row)

        if stations:
            if resumable or fav_pods:
                self._add_section_header(_("Stations"))
            for idx, st in enumerate(stations):
                self._list_box.append(
                    self._build_station_row(
                        st,
                        slot=idx + 1 if idx < 9 else None,
                        sched=sched_by_station.get(st.uuid),
                        sched_paused=paused,
                        tz=tz,
                    )
                )

        if fav_pods:
            if stations or resumable:
                self._add_section_header(_("Podcasts"))
            for show in fav_pods:
                self._list_box.append(self._build_podcast_section(show))

        if extra_subs:
            self._add_section_header(_("Subscribed"))
            for show in extra_subs:
                self._list_box.append(self._build_podcast_section(show))

        if stream_favs:
            self._add_section_header(_("Music"))
            for m_item in stream_favs:
                self._list_box.append(self._build_streaming_row(m_item))

    def _build_streaming_row(self, item: StreamingItem) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-widget-row")
        click = Gtk.GestureClick.new()
        click.connect(
            "released",
            lambda _g, _n, _x, _y, it=item: self._cb_play_streaming(it) if self._cb_play_streaming is not None else None,
        )
        row.add_controller(click)
        row.append(_plain_label("🎵", css=("erm-muted",)))
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(True)
        col.append(_plain_label(item.title, css=("erm-station-name",), ellipsize=True))
        prov = item.provider.replace("_", " ").title()
        sub = " · ".join(p for p in (prov, item.subtitle) if p)
        col.append(_plain_label(sub, css=("erm-muted",), ellipsize=True))
        row.append(col)
        play_btn = Gtk.Button(label="▶")
        play_btn.add_css_class("erm-btn")
        play_btn.set_focus_on_click(False)
        play_btn.set_tooltip_text(_("Play"))
        play_btn.connect(
            "clicked",
            lambda _b, it=item: self._cb_play_streaming(it) if self._cb_play_streaming is not None else None,
        )
        row.append(play_btn)
        return row

    def _build_resumable_row(self, prog: PodcastProgress) -> Gtk.Widget | None:
        ep = prog.to_contribution()
        if ep is None:
            return None
        active = (
            bool(self._snap.is_on_demand)
            and self._snap.contribution is not None
            and podcast_progress_key(self._snap.contribution) == prog.key
            and self._snap.status in ("playing", "connecting", "buffering")
        )
        playing = active and self._snap.status == "playing"

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-widget-row")
        if active:
            row.add_css_class("active")

        click = Gtk.GestureClick.new()
        click.connect("released", lambda _g, _n, _x, _y, item=ep: self._cb_play_contrib(item))
        row.add_controller(click)

        if playing:
            eq = _WidgetEqualizer(playing=True, hex_color=self._accent)
            eq.set_window_visible(self._window_visible)
            eq.set_animations_enabled(self._animations_setting)
            self._row_equalizers.append(eq)
            row.append(eq)
        else:
            row.append(_plain_label("▶", css=("erm-muted",)))

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(True)
        col.append(_plain_label(ep.title, css=("erm-station-name",), ellipsize=True))
        sub = " · ".join(p for p in (prog.show_title or prog.broadcaster, self._format_remaining(prog)) if p)
        col.append(_plain_label(sub, css=("erm-muted",), ellipsize=True))
        bar = Gtk.ProgressBar()
        bar.add_css_class("erm-widget-progress")
        bar.set_fraction(prog.fraction)
        col.append(bar)
        row.append(col)
        return row

    def _build_station_row(
        self,
        st: RadioStation,
        *,
        slot: int | None,
        sched: ScheduleEntry | None,
        sched_paused: bool,
        tz,
    ) -> Gtk.Widget:
        active = (
            not self._snap.is_on_demand
            and self._snap.station is not None
            and self._snap.station.uuid == st.uuid
            and self._snap.status in ("playing", "connecting", "buffering")
        )
        playing = active and self._snap.status == "playing"
        is_fav = any(f.uuid == st.uuid for f in self._fav_stations)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-widget-row")
        if active:
            row.add_css_class("active")

        click = Gtk.GestureClick.new()
        click.connect("released", lambda _g, _n, _x, _y, station=st: self._cb_play_station(station))
        row.add_controller(click)

        if playing:
            eq = _WidgetEqualizer(playing=True, hex_color=self._accent)
            eq.set_window_visible(self._window_visible)
            eq.set_animations_enabled(self._animations_setting)
            self._row_equalizers.append(eq)
            row.append(eq)
        else:
            row.append(_plain_label("◉" if active else "♪", css=("erm-muted",)))

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        col.set_hexpand(True)
        col.append(_plain_label(st.display_name, css=("erm-station-name",), ellipsize=True))
        sub_parts = [p for p in (st.country, st.tags[0] if st.tags else "") if p]
        if sub_parts:
            col.append(_plain_label(" · ".join(sub_parts), css=("erm-muted",), ellipsize=True))
        row.append(col)

        if sched is not None:
            badge_lbl = f"󰥔 {format_time(sched.next_fire_epoch, tz)}"
            badge = _plain_label(badge_lbl, css=("erm-widget-sched-badge", "paused") if sched_paused else ("erm-widget-sched-badge",))
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_tooltip_text(f"{format_time(sched.next_fire_epoch, tz)} · {repeat_label(sched.recurrence)}")
            row.append(badge)

        if slot is not None:
            slot_lbl = _plain_label(str(slot), css=("erm-widget-slot",))
            slot_lbl.set_valign(Gtk.Align.CENTER)
            slot_lbl.set_tooltip_text(_("Shortcut key {0}").format(slot))
            row.append(slot_lbl)

        fav_btn = Gtk.Button(label="★" if is_fav else "☆")
        fav_btn.add_css_class("flat")
        fav_btn.set_focus_on_click(False)
        fav_btn.set_tooltip_text(
            _("Remove {0} from favorites").format(st.display_name)
            if is_fav
            else _("Add {0} to favorites").format(st.display_name)
        )
        fav_btn.connect("clicked", lambda _b, station=st: self._cb_toggle_fav_station(station))
        row.append(fav_btn)
        return row

    def _build_podcast_section(self, show: PodcastShow) -> Gtk.Widget:
        wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        is_fav = self._podcast_store is not None and self._podcast_store.is_favorite(show.id)
        is_loading = self._loading_podcast_id == show.id
        active = (
            bool(self._snap.is_on_demand)
            and self._snap.contribution is not None
            and self._matches_show(show, self._snap.contribution)
            and self._snap.status in ("playing", "connecting", "buffering")
        )
        playing = active and self._snap.status == "playing"
        expanded = self._expanded_podcast_id == show.id
        resumable = self._latest_resumable_for_show(show)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-widget-row")
        if active:
            row.add_css_class("active")

        click = Gtk.GestureClick.new()
        click.connect("released", lambda _g, _n, _x, _y, s=show: self._cb_play_pod_show(s))
        row.add_controller(click)

        if is_loading:
            sp = Gtk.Spinner()
            sp.start()
            row.append(sp)
        elif playing:
            eq = _WidgetEqualizer(playing=True, hex_color=self._accent)
            eq.set_window_visible(self._window_visible)
            eq.set_animations_enabled(self._animations_setting)
            self._row_equalizers.append(eq)
            row.append(eq)
        else:
            row.append(_plain_label("󰍬", css=("erm-muted",)))

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        col.set_hexpand(True)
        col.append(_plain_label(show.title, css=("erm-station-name",), ellipsize=True))
        sub_parts = [p for p in (show.author, self._format_remaining(resumable) if resumable else "") if p]
        if sub_parts:
            col.append(_plain_label(" · ".join(sub_parts), css=("erm-muted",), ellipsize=True))
        if resumable is not None:
            bar = Gtk.ProgressBar()
            bar.add_css_class("erm-widget-progress")
            bar.set_fraction(resumable.fraction)
            col.append(bar)
        row.append(col)

        exp_btn = Gtk.Button(label="▴" if expanded else "▾")
        exp_btn.add_css_class("flat")
        exp_btn.set_focus_on_click(False)
        exp_btn.set_tooltip_text(_("Hide episodes") if expanded else _("Show episodes"))
        exp_btn.connect("clicked", lambda _b, s=show: self._toggle_podcast_expand(s))
        row.append(exp_btn)

        fav_btn = Gtk.Button(label="★" if is_fav else "☆")
        fav_btn.add_css_class("flat")
        fav_btn.set_focus_on_click(False)
        fav_btn.set_tooltip_text(
            _("Remove {0} from favorites").format(show.title)
            if is_fav
            else _("Add {0} to favorites").format(show.title)
        )
        fav_btn.connect("clicked", lambda _b, s=show: self._cb_toggle_fav_pod(s))
        row.append(fav_btn)
        wrapper.append(row)

        if expanded:
            ep_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            ep_box.add_css_class("erm-widget-episodes")
            is_sel = self._selected_podcast is not None and self._selected_podcast.id == show.id
            if is_sel and self._podcast_feed_loading:
                loading_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                sp = Gtk.Spinner()
                sp.start()
                loading_row.append(sp)
                loading_row.append(_plain_label(_("Loading episodes…"), css=("erm-muted",)))
                ep_box.append(loading_row)
            elif is_sel and self._selected_episodes:
                for ep in self._selected_episodes[:6]:
                    ep_box.append(self._build_episode_row(ep))
            else:
                ep_box.append(_plain_label(_("No episodes found in this feed."), css=("erm-muted",)))
            wrapper.append(ep_box)
        return wrapper

    def _build_episode_row(self, ep: AudioContribution) -> Gtk.Widget:
        prog = self._podcast_store.progress_for(ep) if self._podcast_store else None
        active = (
            bool(self._snap.is_on_demand)
            and self._snap.contribution is not None
            and podcast_progress_key(self._snap.contribution) == podcast_progress_key(ep)
            and self._snap.status in ("playing", "connecting", "buffering")
        )
        playing = active and self._snap.status == "playing"
        in_q = self._cb_in_queue(ep.id)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("erm-widget-row")
        if active:
            row.add_css_class("active")

        click = Gtk.GestureClick.new()
        click.connect("released", lambda _g, _n, _x, _y, item=ep: self._cb_play_contrib(item))
        row.add_controller(click)

        if playing:
            eq = _WidgetEqualizer(playing=True, hex_color=self._accent)
            eq.set_window_visible(self._window_visible)
            eq.set_animations_enabled(self._animations_setting)
            self._row_equalizers.append(eq)
            row.append(eq)
        else:
            icon = "✓" if (prog and prog.completed) else "▸"
            row.append(_plain_label(icon, css=("erm-muted",)))

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        col.set_hexpand(True)
        col.append(_plain_label(ep.title, css=("erm-station-name",), ellipsize=True))
        sub_parts: list[str] = []
        if ep.duration_sec > 0:
            sub_parts.append(format_duration(ep.duration_sec))
        if prog and prog.can_resume:
            sub_parts.append(self._format_remaining(prog))
        if sub_parts:
            col.append(_plain_label(" · ".join(sub_parts), css=("erm-muted",), ellipsize=True))
        if prog and prog.can_resume:
            bar = Gtk.ProgressBar()
            bar.add_css_class("erm-widget-progress")
            bar.set_fraction(prog.fraction)
            col.append(bar)
        row.append(col)

        q_btn = Gtk.Button(label="✓" if in_q else "+")
        q_btn.add_css_class("flat")
        q_btn.set_focus_on_click(False)
        q_btn.set_tooltip_text(_("Remove from Up Next") if in_q else _("Add to Up Next"))
        q_btn.connect("clicked", lambda _b, item=ep: self._cb_toggle_queue(item))
        row.append(q_btn)
        if self._cb_add_to_playlist is not None:
            pl_btn = Gtk.Button(label="+PL")
            pl_btn.add_css_class("flat")
            pl_btn.set_focus_on_click(False)
            pl_btn.set_tooltip_text(_("Add to playlist"))
            pl_btn.connect("clicked", lambda _b, item=ep: self._cb_add_to_playlist(item))
            row.append(pl_btn)
        return row
