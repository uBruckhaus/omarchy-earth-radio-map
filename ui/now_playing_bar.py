"""Bottom Now Playing transport bar with ICY track copy, Prev/Next, Retry, spinner, and scroll volume."""

from __future__ import annotations

import math
import time
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk, Pango

from radio.i18n import _
from radio.mpv_player import PlaybackSnapshot
from radio.topic_search import broadcaster_badge_code, format_duration
from radio.world_data import hex_to_rgb


class _LiveEqualizer(Gtk.DrawingArea):
    """Lightweight 5-bar animated audio level meter shown while streaming."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(22)
        self.set_content_height(14)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._on_draw)
        self._playing = False
        self._visible_win = True
        self._color_rgb = (0.40, 0.79, 0.55)
        self._tick_id = 0
        self._phase = 0.0
        self.set_visible(False)

    def set_color(self, hex_color: str) -> None:
        self._color_rgb = hex_to_rgb(hex_color)
        self.queue_draw()

    def set_playing(self, playing: bool) -> None:
        self._playing = bool(playing)
        self.set_visible(self._playing)
        self._sync_tick()

    def set_window_visible(self, visible: bool) -> None:
        self._visible_win = bool(visible)
        self._sync_tick()

    def _sync_tick(self) -> None:
        want = self._playing and self._visible_win
        if want and self._tick_id == 0:
            self._tick_id = self.add_tick_callback(self._on_tick)
        elif not want and self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _on_tick(self, _widget, _clock) -> bool:
        if not (self._playing and self._visible_win):
            self._tick_id = 0
            return False
        self._phase = time.monotonic() * 6.2
        self.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        bars = 5
        gap = 1.6
        bar_w = (width - gap * (bars - 1)) / bars
        r, g, b = self._color_rgb
        cr.set_source_rgba(r, g, b, 0.95)
        freqs = (1.0, 1.45, 0.82, 1.68, 1.18)
        offsets = (0.0, 1.3, 2.7, 0.8, 2.1)
        for i in range(bars):
            val = 0.28 + 0.72 * abs(math.sin(self._phase * freqs[i] + offsets[i]))
            bh = max(2.5, height * val)
            x = i * (bar_w + gap)
            y = height - bh
            cr.rectangle(x, y, bar_w, bh)
            cr.fill()


class NowPlayingBar(Gtk.Box):
    def __init__(
        self,
        *,
        on_toggle_play: Callable[[], None],
        on_stop: Callable[[], None],
        on_toggle_favorite: Callable[[], None],
        on_focus_station: Callable[[], None],
        on_surprise: Callable[[], None],
        on_volume_changed: Callable[[int], None],
        on_toggle_mute: Callable[[], None],
        on_prev: Callable[[], None] | None = None,
        on_next: Callable[[], None] | None = None,
        on_retry: Callable[[], None] | None = None,
        on_copy_track: Callable[[], None] | None = None,
        on_toggle_scan: Callable[[], None] | None = None,
        on_set_sleep_timer: Callable[[int], None] | None = None,
        on_seek: Callable[[float], None] | None = None,
        on_seek_relative: Callable[[float], None] | None = None,
        on_ask_ai: Callable[[], None] | None = None,
        on_open_queue: Callable[[], None] | None = None,
        on_prev_episode: Callable[[], None] | None = None,
        on_next_episode: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("erm-now-bar")

        self._on_volume_changed = on_volume_changed
        self._on_toggle_mute = on_toggle_mute
        self._on_toggle_play = on_toggle_play
        self._on_retry = on_retry or on_toggle_play
        self._on_copy_track = on_copy_track
        self._on_seek = on_seek
        self._on_seek_relative = on_seek_relative
        self._on_ask_ai = on_ask_ai
        self._on_open_queue = on_open_queue
        self._on_prev = on_prev
        self._on_next = on_next
        self._on_prev_episode = on_prev_episode
        self._on_next_episode = on_next_episode
        self._is_on_demand = False
        self._can_prev_episode = False
        self._can_next_episode = False
        self._queue_count = 0
        self._ai_enabled = False
        self._syncing_volume = False
        self._is_muted = False
        self._current_volume = 75
        self._is_error = False
        self._has_station = False
        self._seek_duration = 0.0
        self._last_seek_sent_ts = 0.0
        self._seek_suppress_until = 0.0
        self._compact = False
        self._narrow = False
        self._scan_active = False
        self._scan_seconds = 0

        # Optional top On-Demand seek bar (automatically hidden on live radio)
        self._seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._seek_row.add_css_class("erm-seek-row")
        self._seek_row.set_visible(False)

        self._seek_back_btn = Gtk.Button(label="−15s")
        self._seek_back_btn.add_css_class("erm-seek-btn")
        self._seek_back_btn.set_focus_on_click(False)
        self._seek_back_btn.set_tooltip_text(_("Seek back 15 seconds"))
        self._seek_back_btn.connect(
            "clicked", lambda _b: self._on_seek_relative(-15.0) if self._on_seek_relative else None
        )
        self._seek_row.append(self._seek_back_btn)

        self._seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 1.0)
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.set_focus_on_click(False)
        self._seek_scale.connect("change-value", self._on_seek_scale_change_value)
        self._seek_row.append(self._seek_scale)

        self._seek_fwd_btn = Gtk.Button(label="+15s")
        self._seek_fwd_btn.add_css_class("erm-seek-btn")
        self._seek_fwd_btn.set_focus_on_click(False)
        self._seek_fwd_btn.set_tooltip_text(_("Seek forward 15 seconds"))
        self._seek_fwd_btn.connect(
            "clicked", lambda _b: self._on_seek_relative(15.0) if self._on_seek_relative else None
        )
        self._seek_row.append(self._seek_fwd_btn)

        self._time_lbl = Gtk.Label(label="00:00 / 00:00")
        self._time_lbl.add_css_class("erm-station-meta")
        self._time_lbl.set_valign(Gtk.Align.CENTER)
        self._seek_row.append(self._time_lbl)
        self.append(self._seek_row)

        main_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._main_row = main_row
        self.append(main_row)

        # Second row used only in narrow / Mini-player layout so station info keeps full width
        narrow_ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        narrow_ctrl_row.add_css_class("erm-now-ctrl-row")
        narrow_ctrl_row.set_visible(False)
        self._narrow_ctrl_row = narrow_ctrl_row
        self._narrow_spacer = Gtk.Box()
        self._narrow_spacer.set_hexpand(True)
        self.append(narrow_ctrl_row)

        # Left: station info (click station name/badge -> map; click track -> copy)
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        info_box.set_hexpand(True)
        self._info_box = info_box

        self._badge = Gtk.Label(label="FM")
        self._badge.add_css_class("erm-monogram")
        self._badge.set_valign(Gtk.Align.CENTER)
        self._badge.set_cursor_from_name("pointer")
        self._badge.set_tooltip_text(_("Show on map"))
        badge_click = Gtk.GestureClick()
        badge_click.set_button(1)
        badge_click.connect("released", lambda _g, _n, _x, _y: on_focus_station())
        self._badge.add_controller(badge_click)
        info_box.append(self._badge)

        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text_col.set_hexpand(True)
        text_col.set_valign(Gtk.Align.CENTER)

        top_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._station_lbl = Gtk.Label(label=_("Pick any radio beacon to listen"))
        self._station_lbl.add_css_class("erm-station-name")
        self._station_lbl.add_css_class("erm-clickable-lbl")
        self._station_lbl.set_xalign(0.0)
        self._station_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._station_lbl.set_max_width_chars(34)
        self._station_lbl.set_cursor_from_name("pointer")
        self._station_lbl.set_tooltip_text(_("Show on map"))
        st_click = Gtk.GestureClick()
        st_click.set_button(1)
        st_click.connect("released", lambda _g, _n, _x, _y: on_focus_station())
        self._station_lbl.add_controller(st_click)
        top_line.append(self._station_lbl)

        self._equalizer = _LiveEqualizer()
        top_line.append(self._equalizer)

        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.add_css_class("erm-station-meta")
        self._status_lbl.set_ellipsize(Pango.EllipsizeMode.END)  # "● LIVE · MP3 128k" may shorten
        self._status_lbl.set_width_chars(4)
        top_line.append(self._status_lbl)
        text_col.append(top_line)

        track_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._track_lbl = Gtk.Label(label=_("Click a station on the 3D Atlas or OpenStreetMap"))
        self._track_lbl.add_css_class("erm-station-meta")
        self._track_lbl.set_xalign(0.0)
        self._track_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._track_lbl.set_max_width_chars(52)
        if self._on_copy_track is not None:
            self._track_lbl.add_css_class("erm-clickable-lbl")
            self._track_lbl.set_cursor_from_name("pointer")
            trk_click = Gtk.GestureClick()
            trk_click.set_button(1)
            trk_click.connect("released", lambda _g, _n, _x, _y: self._handle_copy_click())
            self._track_lbl.add_controller(trk_click)
        track_line.append(self._track_lbl)

        self._copy_btn = Gtk.Button(label="󰆏")
        self._copy_btn.add_css_class("erm-collapse-btn")
        self._copy_btn.set_focus_on_click(False)
        self._copy_btn.set_tooltip_text(_("Copy song title (C)"))
        self._copy_btn.set_visible(False)
        self._copy_btn.connect("clicked", lambda _b: self._handle_copy_click())
        track_line.append(self._copy_btn)
        text_col.append(track_line)

        info_box.append(text_col)
        main_row.append(info_box)

        # Center: dedicated transport cluster (Prev · Play/Pause · Next · Stop)
        transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        transport.add_css_class("erm-transport-group")
        transport.set_valign(Gtk.Align.CENTER)
        self._transport_box = transport

        self._prev_btn: Gtk.Button | None = None
        if on_prev is not None or on_prev_episode is not None:
            prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
            prev_btn.add_css_class("erm-icon-btn")
            prev_btn.set_focus_on_click(False)
            prev_btn.set_tooltip_text(_("Previous station ([)"))
            prev_btn.connect("clicked", lambda _b: self._handle_prev_click())
            self._prev_btn = prev_btn
            transport.append(prev_btn)

        self._play_btn = Gtk.Button(label="▶")
        self._play_btn.add_css_class("erm-btn")
        self._play_btn.add_css_class("erm-now-play-btn")
        self._play_btn.set_focus_on_click(False)
        self._play_btn.set_tooltip_text(_("Play / Pause (Space)"))
        self._play_btn.connect("clicked", self._on_play_btn_clicked)
        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(15, 15)
        transport.append(self._play_btn)

        self._next_btn: Gtk.Button | None = None
        if on_next is not None or on_next_episode is not None:
            next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
            next_btn.add_css_class("erm-icon-btn")
            next_btn.set_focus_on_click(False)
            next_btn.set_tooltip_text(_("Next station (])"))
            next_btn.connect("clicked", lambda _b: self._handle_next_click())
            self._next_btn = next_btn
            transport.append(next_btn)

        self._stop_btn = Gtk.Button(label="■")
        self._stop_btn.add_css_class("erm-icon-btn")
        self._stop_btn.set_focus_on_click(False)
        self._stop_btn.set_tooltip_text(_("Stop (S)"))
        self._stop_btn.connect("clicked", lambda _b: on_stop())
        transport.append(self._stop_btn)

        main_row.append(transport)

        # Secondary actions cluster (Favorite · Queue · active pills · More)
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        controls.add_css_class("erm-now-actions")
        controls.set_valign(Gtk.Align.CENTER)
        self._actions_box = controls

        self._fav_btn = Gtk.Button(label="☆")
        self._fav_btn.add_css_class("erm-icon-btn")
        self._fav_btn.set_focus_on_click(False)
        self._fav_btn.set_tooltip_text(_("Favorite (F)"))
        self._fav_btn.connect("clicked", lambda _b: on_toggle_favorite())
        controls.append(self._fav_btn)

        self._ask_ai_btn: Gtk.Button | None = None
        if on_ask_ai is not None:
            ai_btn = Gtk.Button(label="✨")
            ai_btn.add_css_class("erm-icon-btn")
            ai_btn.set_focus_on_click(False)
            ai_btn.set_tooltip_text(_("Ask AI about what's playing"))
            ai_btn.set_visible(False)
            ai_btn.connect("clicked", lambda _b: on_ask_ai())
            self._ask_ai_btn = ai_btn

        # Direct Up Next button with live count badge
        self._queue_btn: Gtk.Button | None = None
        self._queue_badge: Gtk.Label | None = None
        if on_open_queue is not None:
            q_wrap = Gtk.Overlay()
            q_btn = Gtk.Button(label="≡")
            q_btn.add_css_class("erm-icon-btn")
            q_btn.set_focus_on_click(False)
            q_btn.set_tooltip_text(_("Up Next"))
            q_btn.connect("clicked", lambda _b: on_open_queue())
            q_wrap.set_child(q_btn)
            q_badge = Gtk.Label(label="")
            q_badge.add_css_class("erm-count-badge")
            q_badge.set_halign(Gtk.Align.END)
            q_badge.set_valign(Gtk.Align.START)
            q_badge.set_can_target(False)
            q_badge.set_visible(False)
            q_wrap.add_overlay(q_badge)
            self._queue_btn = q_btn
            self._queue_badge = q_badge
            controls.append(q_wrap)

        # Active-state pills (hidden unless scan or sleep timer is running)
        self._scan_btn: Gtk.Button | None = None
        if on_toggle_scan is not None:
            scan_btn = Gtk.Button(label=_("Scan"))
            scan_btn.add_css_class("erm-btn")
            scan_btn.add_css_class("active")
            scan_btn.set_focus_on_click(False)
            scan_btn.set_tooltip_text(_("Stop scan mode"))
            scan_btn.set_visible(False)
            scan_btn.connect("clicked", lambda _b: on_toggle_scan())
            self._scan_btn = scan_btn
            controls.append(scan_btn)

        self._sleep_btn: Gtk.MenuButton | None = None
        if on_set_sleep_timer is not None:
            sleep_btn = Gtk.MenuButton(label="🌙")
            sleep_btn.add_css_class("erm-icon-btn")
            sleep_btn.set_focus_on_click(False)
            sleep_btn.set_tooltip_text(_("Sleep timer (T)"))
            sleep_btn.set_visible(False)
            sleep_pop = Gtk.Popover()
            sp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            sp_box.set_margin_top(6)
            sp_box.set_margin_bottom(6)
            sp_box.set_margin_start(6)
            sp_box.set_margin_end(6)
            sp_hdr = Gtk.Label(label=_("SLEEP TIMER"))
            sp_hdr.add_css_class("erm-section-title")
            sp_hdr.set_xalign(0.0)
            sp_box.append(sp_hdr)
            for mins in (0, 15, 30, 60, 90):
                lbl = _("Off") if mins == 0 else _("{0} min").format(mins)
                b = Gtk.Button(label=lbl)
                b.add_css_class("erm-btn")
                b.set_focus_on_click(False)
                b.connect("clicked", lambda _b, m=mins, pop=sleep_pop: (pop.popdown(), on_set_sleep_timer(m)))
                sp_box.append(b)
            sleep_pop.set_child(sp_box)
            sleep_btn.set_popover(sleep_pop)
            self._sleep_btn = sleep_btn
            controls.append(sleep_btn)

        # Keep reference for backwards-compatible surprise button access
        self._surprise_btn = Gtk.Button(label=_("Surprise me"))
        self._surprise_btn.add_css_class("erm-btn")
        self._surprise_btn.set_focus_on_click(False)
        self._surprise_btn.set_tooltip_text(_("Tune to a random station (R)"))
        self._surprise_btn.connect("clicked", lambda _b: on_surprise())

        # Overflow "More (⋯)" popover consolidating secondary actions
        more_btn = Gtk.MenuButton(label="⋯")
        more_btn.add_css_class("erm-icon-btn")
        more_btn.set_focus_on_click(False)
        more_btn.set_tooltip_text(_("More controls"))
        more_pop = Gtk.Popover()
        mp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        mp_box.set_margin_top(6)
        mp_box.set_margin_bottom(6)
        mp_box.set_margin_start(6)
        mp_box.set_margin_end(6)

        if self._ask_ai_btn is not None:
            ask_label = _("Ask AI about what's playing")
            ai_pop_btn = Gtk.Button(label=f"✨ {ask_label}")
            ai_pop_btn.add_css_class("erm-btn")
            ai_pop_btn.set_focus_on_click(False)
            ai_pop_btn.set_visible(False)
            ai_pop_btn.connect("clicked", lambda _b, p=more_pop: (p.popdown(), on_ask_ai()))
            self._ask_ai_btn = ai_pop_btn
            mp_box.append(ai_pop_btn)

        surp_pop_btn = Gtk.Button(label=f"🎲 {_('Surprise me')} (R)")
        surp_pop_btn.add_css_class("erm-btn")
        surp_pop_btn.set_focus_on_click(False)
        surp_pop_btn.connect("clicked", lambda _b, p=more_pop: (p.popdown(), on_surprise()))
        mp_box.append(surp_pop_btn)

        if on_toggle_scan is not None:
            scan_pop_btn = Gtk.Button(label=f"📡 {_('Scan')} (X)")
            scan_pop_btn.add_css_class("erm-btn")
            scan_pop_btn.set_focus_on_click(False)
            scan_pop_btn.connect("clicked", lambda _b, p=more_pop: (p.popdown(), on_toggle_scan()))
            mp_box.append(scan_pop_btn)

        if on_set_sleep_timer is not None:
            mp_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            sl_hdr = Gtk.Label(label=_("SLEEP TIMER"))
            sl_hdr.add_css_class("erm-section-title")
            sl_hdr.set_xalign(0.0)
            mp_box.append(sl_hdr)
            for mins in (0, 15, 30, 60, 90):
                lbl = _("Off") if mins == 0 else _("{0} min").format(mins)
                b = Gtk.Button(label=lbl)
                b.add_css_class("erm-btn")
                b.set_focus_on_click(False)
                b.connect("clicked", lambda _b, m=mins, p=more_pop: (p.popdown(), on_set_sleep_timer(m)))
                mp_box.append(b)

        more_pop.set_child(mp_box)
        more_btn.set_popover(more_pop)
        self._more_btn = more_btn
        controls.append(more_btn)

        main_row.append(controls)

        # Right: Mute + Volume slider (with mouse-wheel support)
        vol_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        vol_box.set_valign(Gtk.Align.CENTER)
        self._vol_box = vol_box

        self._mute_btn = Gtk.Button(label="󰕾")
        self._mute_btn.add_css_class("erm-icon-btn")
        self._mute_btn.set_focus_on_click(False)
        self._mute_btn.set_tooltip_text(_("Mute / Unmute (M)"))
        self._mute_btn.connect("clicked", lambda _b: on_toggle_mute())
        vol_box.append(self._mute_btn)

        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_size_request(92, -1)
        self._vol_scale.set_value(75)
        self._vol_scale.set_focus_on_click(False)
        self._vol_scale.connect("value-changed", self._on_scale_changed)
        vol_box.append(self._vol_scale)

        self._vol_lbl = Gtk.Label(label="75%")
        self._vol_lbl.add_css_class("erm-station-meta")
        self._vol_lbl.set_width_chars(4)
        vol_box.append(self._vol_lbl)

        vol_scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        vol_scroll.connect("scroll", self._on_volume_scroll)
        vol_box.add_controller(vol_scroll)
        main_row.append(vol_box)

        # Compact volume popover button shown in narrow / Mini-player layout
        self._vol_pop_btn = Gtk.MenuButton(label="󰕾")
        self._vol_pop_btn.add_css_class("erm-icon-btn")
        self._vol_pop_btn.set_focus_on_click(False)
        self._vol_pop_btn.set_tooltip_text(_("Volume"))
        self._vol_pop_btn.set_visible(False)
        vol_pop = Gtk.Popover()
        vp_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        vp_box.set_margin_top(6)
        vp_box.set_margin_bottom(6)
        vp_box.set_margin_start(8)
        vp_box.set_margin_end(8)
        self._vol_pop_mute_btn = Gtk.Button(label="󰕾")
        self._vol_pop_mute_btn.add_css_class("erm-icon-btn")
        self._vol_pop_mute_btn.set_focus_on_click(False)
        self._vol_pop_mute_btn.set_tooltip_text(_("Mute / Unmute (M)"))
        self._vol_pop_mute_btn.connect("clicked", lambda _b: on_toggle_mute())
        vp_box.append(self._vol_pop_mute_btn)
        self._vol_pop_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._vol_pop_scale.set_draw_value(False)
        self._vol_pop_scale.set_size_request(110, -1)
        self._vol_pop_scale.set_value(75)
        self._vol_pop_scale.set_focus_on_click(False)
        self._vol_pop_scale.connect("value-changed", self._on_scale_changed)
        vp_box.append(self._vol_pop_scale)
        vol_pop.set_child(vp_box)
        self._vol_pop_btn.set_popover(vol_pop)
        vp_scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        vp_scroll.connect("scroll", self._on_volume_scroll)
        self._vol_pop_btn.add_controller(vp_scroll)
        controls.append(self._vol_pop_btn)

    def _on_seek_scale_change_value(self, _scale: Gtk.Scale, _scroll_type, value: float) -> bool:
        if self._on_seek is None:
            return False
        clamped = max(0.0, float(value))
        if self._seek_duration > 0.0:
            clamped = min(clamped, self._seek_duration)
        now = time.monotonic()
        self._seek_suppress_until = now + 0.45
        if self._seek_duration > 0.0:
            self._time_lbl.set_text(f"{format_duration(clamped)} / {format_duration(self._seek_duration)}")
        else:
            self._time_lbl.set_text(format_duration(clamped))
        if (now - self._last_seek_sent_ts) >= 0.14:
            self._last_seek_sent_ts = now
            self._on_seek(clamped)
        return False

    def _on_play_btn_clicked(self, _btn: Gtk.Button) -> None:
        if self._is_error:
            self._on_retry()
        else:
            self._on_toggle_play()

    def _handle_copy_click(self) -> None:
        if self._has_station and self._on_copy_track is not None:
            self._on_copy_track()

    def _handle_prev_click(self) -> None:
        if self._is_on_demand:
            if self._can_prev_episode and self._on_prev_episode is not None:
                self._on_prev_episode()
        elif self._on_prev is not None:
            self._on_prev()

    def _handle_next_click(self) -> None:
        if self._is_on_demand:
            if self._can_next_episode and self._on_next_episode is not None:
                self._on_next_episode()
        elif self._on_next is not None:
            self._on_next()

    def set_queue_count(self, count: int) -> None:
        self._queue_count = max(0, int(count))
        if self._queue_badge is not None:
            self._queue_badge.set_text(str(self._queue_count) if self._queue_count > 0 else "")
            self._queue_badge.set_visible(self._queue_count > 0)
        if self._queue_btn is not None:
            if self._queue_count > 0:
                self._queue_btn.add_css_class("active")
            else:
                self._queue_btn.remove_css_class("active")

    def set_episode_nav(self, *, can_prev: bool, can_next: bool) -> None:
        self._can_prev_episode = bool(can_prev)
        self._can_next_episode = bool(can_next)
        self._sync_prev_next()

    def _sync_prev_next(self) -> None:
        if self._prev_btn is not None:
            if self._is_on_demand:
                self._prev_btn.set_sensitive(self._can_prev_episode)
                self._prev_btn.set_tooltip_text(_("Previous queued episode"))
            else:
                self._prev_btn.set_sensitive(True)
                self._prev_btn.set_tooltip_text(_("Previous station ([)"))
        if self._next_btn is not None:
            if self._is_on_demand:
                self._next_btn.set_sensitive(self._can_next_episode)
                self._next_btn.set_tooltip_text(_("Next queued episode"))
            else:
                self._next_btn.set_sensitive(True)
                self._next_btn.set_tooltip_text(_("Next station (])"))

    def _on_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing_volume:
            return
        val = int(round(scale.get_value()))
        self._current_volume = val
        self._vol_lbl.set_text(f"{val}%")
        self._syncing_volume = True
        if scale is not self._vol_scale and abs(self._vol_scale.get_value() - val) >= 0.5:
            self._vol_scale.set_value(val)
        if scale is not self._vol_pop_scale and abs(self._vol_pop_scale.get_value() - val) >= 0.5:
            self._vol_pop_scale.set_value(val)
        self._syncing_volume = False
        if self._is_muted and val > 0:
            self._is_muted = False
            self._on_toggle_mute()
        self._on_volume_changed(val)

    def _on_volume_scroll(self, ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if dy == 0:
            return False
        step = -5 if dy > 0 else 5
        if self._is_muted:
            if step < 0:
                return True
            self._is_muted = False
            self._on_toggle_mute()
            new_vol = max(step, self._current_volume)
        else:
            new_vol = max(0, min(100, self._current_volume + step))
        self._current_volume = new_vol
        self._syncing_volume = True
        self._vol_scale.set_value(new_vol)
        self._vol_pop_scale.set_value(new_vol)
        self._vol_lbl.set_text(f"{new_vol}%")
        self._syncing_volume = False
        self._on_volume_changed(new_vol)
        return True

    def set_compact(self, compact: bool) -> None:
        """Narrow windows: icon buttons instead of "Surprise me" / "Scan" and a shorter volume
        slider, so every control fits and the station info keeps room (tooltips keep the names)."""
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        self._surprise_btn.set_label("🎲" if compact else _("Surprise me"))
        self._vol_scale.set_size_request(68 if compact else 92, -1)
        self._vol_lbl.set_visible(not compact)
        self._apply_scan_label()

    @property
    def compact(self) -> bool:
        return self._compact

    def set_narrow(self, narrow: bool) -> None:
        """Mini-player / narrow layout: stack station info above a clean transport + actions row."""
        narrow = bool(narrow)
        if narrow == self._narrow:
            return
        self._narrow = narrow
        if narrow:
            self.add_css_class("narrow")
            for w in (self._transport_box, self._actions_box):
                if w.get_parent() is self._main_row:
                    self._main_row.remove(w)
            if self._transport_box.get_parent() is None:
                self._narrow_ctrl_row.append(self._transport_box)
            if self._narrow_spacer.get_parent() is None:
                self._narrow_ctrl_row.append(self._narrow_spacer)
            if self._actions_box.get_parent() is None:
                self._narrow_ctrl_row.append(self._actions_box)
            self._vol_box.set_visible(False)
            self._vol_pop_btn.set_visible(True)
            self._narrow_ctrl_row.set_visible(True)
        else:
            self.remove_css_class("narrow")
            for w in (self._transport_box, self._narrow_spacer, self._actions_box):
                if w.get_parent() is self._narrow_ctrl_row:
                    self._narrow_ctrl_row.remove(w)
            self._narrow_ctrl_row.set_visible(False)
            self._vol_pop_btn.set_visible(False)
            self._vol_box.set_visible(True)
            if self._vol_box.get_parent() is self._main_row:
                self._main_row.remove(self._vol_box)
            if self._transport_box.get_parent() is None:
                self._main_row.append(self._transport_box)
            if self._actions_box.get_parent() is None:
                self._main_row.append(self._actions_box)
            if self._vol_box.get_parent() is None:
                self._main_row.append(self._vol_box)

    @property
    def narrow(self) -> bool:
        return self._narrow

    def set_equalizer_color(self, hex_color: str) -> None:
        self._equalizer.set_color(hex_color)

    def set_window_visible(self, visible: bool) -> None:
        self._equalizer.set_window_visible(visible)

    def set_ai_enabled(self, enabled: bool) -> None:
        self._ai_enabled = bool(enabled)
        if self._ask_ai_btn is not None:
            self._ask_ai_btn.set_visible(self._ai_enabled and self._has_station)

    def set_sleep_remaining(self, seconds: int) -> None:
        if self._sleep_btn is None:
            return
        if seconds > 0:
            m, s = divmod(seconds, 60)
            self._sleep_btn.set_label(f"🌙 {m}:{s:02d}")
            self._sleep_btn.add_css_class("active")
            self._sleep_btn.set_visible(True)
        else:
            self._sleep_btn.set_label("🌙")
            self._sleep_btn.remove_css_class("active")
            self._sleep_btn.set_visible(False)

    def open_sleep_popover(self) -> None:
        if self._sleep_btn is not None:
            self._sleep_btn.set_visible(True)
            pop = self._sleep_btn.get_popover()
            if pop is not None:
                if pop.get_visible():
                    pop.popdown()
                else:
                    pop.popup()

    def set_scan_state(self, active: bool, seconds_left: int = 0) -> None:
        if self._scan_btn is None:
            return
        self._scan_active = bool(active)
        self._scan_seconds = int(seconds_left)
        self._scan_btn.set_visible(self._scan_active)
        if active:
            self._scan_btn.add_css_class("active")
        else:
            self._scan_btn.remove_css_class("active")
        self._apply_scan_label()

    def _apply_scan_label(self) -> None:
        if self._scan_btn is None:
            return
        name = "📡" if self._compact else _("Scan")
        if self._scan_active:
            self._scan_btn.set_label(f"{name} {self._scan_seconds}s" if self._compact
                                     else f"{name} · {self._scan_seconds}s")
        else:
            self._scan_btn.set_label(name)

    def update(self, snap: PlaybackSnapshot, *, is_favorite: bool) -> None:
        st = snap.station
        self._has_station = st is not None
        self._is_on_demand = bool(snap.is_on_demand)
        self._sync_prev_next()
        if self._ask_ai_btn is not None:
            self._ask_ai_btn.set_visible(self._ai_enabled and self._has_station)
        self._is_error = snap.status == "error"
        self._is_muted = snap.muted
        self._current_volume = snap.volume

        if st is None:
            self._badge.set_text("FM")
            self._station_lbl.set_text(_("Pick any radio beacon to listen"))
            self._station_lbl.set_tooltip_text(None)
            self._track_lbl.set_text(_("Click a station on the 3D Atlas or OpenStreetMap"))
            self._track_lbl.set_tooltip_text(None)
            self._status_lbl.set_text("")
            self._equalizer.set_playing(False)
            self._copy_btn.set_visible(False)
            self._fav_btn.set_sensitive(False)
            self._play_btn.set_sensitive(False)
            self._stop_btn.set_sensitive(False)
            self._seek_row.set_visible(False)
        else:
            contrib = snap.contribution
            if snap.is_on_demand:
                self._badge.set_text(
                    broadcaster_badge_code(contrib.broadcaster) if contrib is not None else "OD"
                )
            else:
                self._badge.set_text(st.country_code[:2] if st.country_code else "FM")
            self._station_lbl.set_text(st.display_name)
            self._station_lbl.set_tooltip_text(
                f"{st.display_name} — {_('Show on map')}" if st.has_geo else st.display_name
            )
            self._fav_btn.set_sensitive(not snap.is_on_demand)
            self._play_btn.set_sensitive(True)
            self._stop_btn.set_sensitive(snap.status not in ("stopped", "error"))

            codec = snap.live_codec or st.codec
            br = snap.live_bitrate or st.bitrate
            qual = " · ".join(p for p in (codec, f"{br} kbps" if br > 0 else "") if p)
            loc = st.location_label

            self._status_lbl.remove_css_class("erm-live-dot")
            self._status_lbl.remove_css_class("erm-err-text")
            self._equalizer.set_playing(snap.status == "playing")
            if snap.status == "playing":
                self._status_lbl.add_css_class("erm-live-dot")
                mode_lbl = _("ON DEMAND") if snap.is_on_demand else _("LIVE")
                self._status_lbl.set_text(f"● {mode_lbl}" + (f" · {qual}" if qual else ""))
            elif snap.status == "connecting":
                self._status_lbl.set_text(_("Connecting…"))
            elif snap.status == "buffering":
                self._status_lbl.set_text(_("Buffering…"))
            elif snap.status == "paused":
                self._status_lbl.set_text(_("Paused"))
            elif snap.status == "error":
                self._status_lbl.add_css_class("erm-err-text")
                self._status_lbl.set_text(_(snap.error_message) if snap.error_message else _("Stream unavailable"))
            else:
                self._status_lbl.set_text(qual)
            self._status_lbl.set_tooltip_text(self._status_lbl.get_text() or None)

            if snap.is_on_demand and contrib is not None:
                sub = " · ".join(p for p in (contrib.broadcaster, contrib.show_title) if p) or _("On-demand audio")
                self._track_lbl.set_text(sub)
                self._track_lbl.set_tooltip_text(f"{contrib.title}\n{sub}")
                self._copy_btn.set_visible(self._on_copy_track is not None)
            elif snap.stream_title:
                self._track_lbl.set_text(snap.stream_title)
                self._track_lbl.set_tooltip_text(f"{snap.stream_title}\n{_('Click to copy')}")
                self._copy_btn.set_visible(self._on_copy_track is not None)
            elif loc:
                self._track_lbl.set_text(loc)
                self._track_lbl.set_tooltip_text(loc)
                self._copy_btn.set_visible(self._on_copy_track is not None)
            else:
                fallback = qual or _("Live radio")
                self._track_lbl.set_text(fallback)
                self._track_lbl.set_tooltip_text(fallback)
                self._copy_btn.set_visible(self._on_copy_track is not None)

            # On-demand seek bar
            show_seek = snap.is_on_demand and (
                snap.duration_sec > 0.0
                or snap.position_sec > 0.0
                or snap.status in ("playing", "paused", "buffering")
            )
            self._seek_row.set_visible(show_seek)
            if show_seek:
                dur = max(0.0, float(snap.duration_sec))
                pos = max(0.0, float(snap.position_sec))
                self._seek_duration = dur
                hi = max(1.0, dur, pos)
                if time.monotonic() >= self._seek_suppress_until:
                    self._seek_scale.set_range(0.0, hi)
                    self._seek_scale.set_value(min(pos, hi))
                    if dur > 0.0:
                        self._time_lbl.set_text(f"{format_duration(pos)} / {format_duration(dur)}")
                    else:
                        self._time_lbl.set_text(format_duration(pos))
                can_seek = snap.status in ("playing", "paused", "buffering")
                self._seek_scale.set_sensitive(can_seek)
                self._seek_back_btn.set_sensitive(can_seek)
                self._seek_fwd_btn.set_sensitive(can_seek)

        # Play / Pause / Connecting Spinner / Retry button
        self._play_btn.remove_css_class("playing")
        self._play_btn.remove_css_class("retry")
        if snap.status in ("connecting", "buffering"):
            self._play_btn.set_child(self._spinner)
            self._spinner.start()
            self._play_btn.add_css_class("playing")
            self._play_btn.set_tooltip_text(_("Connecting…"))
        else:
            self._spinner.stop()
            if snap.status == "playing":
                self._play_btn.set_label("❚❚")
                self._play_btn.add_css_class("playing")
                self._play_btn.set_tooltip_text(_("Play / Pause (Space)"))
            elif snap.status == "error":
                self._play_btn.set_label(f"↻ {_('Retry')}")
                self._play_btn.add_css_class("retry")
                self._play_btn.set_tooltip_text(_("Retry stream"))
            else:
                self._play_btn.set_label("▶")
                self._play_btn.set_tooltip_text(_("Play / Pause (Space)"))

        # Favorite star
        self._fav_btn.set_label("★" if is_favorite else "☆")
        if is_favorite:
            self._fav_btn.add_css_class("active")
        else:
            self._fav_btn.remove_css_class("active")

        # Mute & volume (show 0 when muted so dragging > 0 unmutes intuitively)
        shown_vol = 0 if snap.muted else snap.volume
        vol_icon = "󰖁" if snap.muted or snap.volume == 0 else "󰕾"
        self._mute_btn.set_label(vol_icon)
        self._vol_pop_btn.set_label(vol_icon)
        self._vol_pop_mute_btn.set_label(vol_icon)
        self._syncing_volume = True
        if abs(self._vol_scale.get_value() - shown_vol) >= 0.5:
            self._vol_scale.set_value(shown_vol)
        if abs(self._vol_pop_scale.get_value() - shown_vol) >= 0.5:
            self._vol_pop_scale.set_value(shown_vol)
        self._vol_lbl.set_text(f"{shown_vol}%")
        self._syncing_volume = False
