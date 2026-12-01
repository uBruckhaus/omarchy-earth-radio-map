"""Bottom Now Playing transport bar with ICY track copy, Prev/Next, Retry, spinner, and scroll volume."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk, Pango

from radio.i18n import _
from radio.mpv_player import PlaybackSnapshot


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
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.add_css_class("erm-now-bar")

        self._on_volume_changed = on_volume_changed
        self._on_toggle_mute = on_toggle_mute
        self._on_toggle_play = on_toggle_play
        self._on_retry = on_retry or on_toggle_play
        self._on_copy_track = on_copy_track
        self._syncing_volume = False
        self._is_muted = False
        self._current_volume = 75
        self._is_error = False
        self._has_station = False

        # Left: station info (click station name/badge -> map; click track -> copy)
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        info_box.set_hexpand(True)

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

        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.add_css_class("erm-station-meta")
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
        self.append(info_box)

        # Center: transport controls
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        controls.set_valign(Gtk.Align.CENTER)

        self._fav_btn = Gtk.Button(label="☆")
        self._fav_btn.add_css_class("erm-icon-btn")
        self._fav_btn.set_focus_on_click(False)
        self._fav_btn.set_tooltip_text(_("Favorite (F)"))
        self._fav_btn.connect("clicked", lambda _b: on_toggle_favorite())
        controls.append(self._fav_btn)

        self._prev_btn: Gtk.Button | None = None
        if on_prev is not None:
            prev_btn = Gtk.Button(label="⏮")
            prev_btn.add_css_class("erm-icon-btn")
            prev_btn.set_focus_on_click(False)
            prev_btn.set_tooltip_text(_("Previous station ([)"))
            prev_btn.connect("clicked", lambda _b: on_prev())
            self._prev_btn = prev_btn
            controls.append(prev_btn)

        self._play_btn = Gtk.Button(label="▶")
        self._play_btn.add_css_class("erm-btn")
        self._play_btn.set_focus_on_click(False)
        self._play_btn.set_tooltip_text(_("Play / Pause (Space)"))
        self._play_btn.connect("clicked", self._on_play_btn_clicked)
        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(15, 15)
        controls.append(self._play_btn)

        self._next_btn: Gtk.Button | None = None
        if on_next is not None:
            next_btn = Gtk.Button(label="⏭")
            next_btn.add_css_class("erm-icon-btn")
            next_btn.set_focus_on_click(False)
            next_btn.set_tooltip_text(_("Next station (])"))
            next_btn.connect("clicked", lambda _b: on_next())
            self._next_btn = next_btn
            controls.append(next_btn)

        self._stop_btn = Gtk.Button(label="■")
        self._stop_btn.add_css_class("erm-icon-btn")
        self._stop_btn.set_focus_on_click(False)
        self._stop_btn.set_tooltip_text(_("Stop (S)"))
        self._stop_btn.connect("clicked", lambda _b: on_stop())
        controls.append(self._stop_btn)

        self._surprise_btn = Gtk.Button(label=_("Surprise me"))
        self._surprise_btn.add_css_class("erm-btn")
        self._surprise_btn.set_focus_on_click(False)
        self._surprise_btn.set_tooltip_text(_("Tune to a random station (R)"))
        self._surprise_btn.connect("clicked", lambda _b: on_surprise())
        controls.append(self._surprise_btn)
        self.append(controls)

        # Right: Mute + Volume slider (with mouse-wheel support)
        vol_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        vol_box.set_valign(Gtk.Align.CENTER)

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
        self.append(vol_box)

    def _on_play_btn_clicked(self, _btn: Gtk.Button) -> None:
        if self._is_error:
            self._on_retry()
        else:
            self._on_toggle_play()

    def _handle_copy_click(self) -> None:
        if self._has_station and self._on_copy_track is not None:
            self._on_copy_track()

    def _on_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing_volume:
            return
        val = int(round(scale.get_value()))
        self._current_volume = val
        self._vol_lbl.set_text(f"{val}%")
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
        self._vol_lbl.set_text(f"{new_vol}%")
        self._syncing_volume = False
        self._on_volume_changed(new_vol)
        return True

    def set_compact(self, compact: bool) -> None:
        """Adapt button labels on narrow windows (< 740px) so station info keeps room."""
        self._surprise_btn.set_label("🎲" if compact else _("Surprise me"))
        self._vol_scale.set_size_request(68 if compact else 92, -1)

    def update(self, snap: PlaybackSnapshot, *, is_favorite: bool) -> None:
        st = snap.station
        self._has_station = st is not None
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
            self._copy_btn.set_visible(False)
            self._fav_btn.set_sensitive(False)
            self._play_btn.set_sensitive(False)
            self._stop_btn.set_sensitive(False)
        else:
            self._badge.set_text(st.country_code[:2] if st.country_code else "FM")
            self._station_lbl.set_text(st.display_name)
            self._station_lbl.set_tooltip_text(
                f"{st.display_name} — {_('Show on map')}" if st.has_geo else st.display_name
            )
            self._fav_btn.set_sensitive(True)
            self._play_btn.set_sensitive(True)
            self._stop_btn.set_sensitive(snap.status not in ("stopped", "error"))

            codec = snap.live_codec or st.codec
            br = snap.live_bitrate or st.bitrate
            qual = " · ".join(p for p in (codec, f"{br} kbps" if br > 0 else "") if p)
            loc = st.location_label

            self._status_lbl.remove_css_class("erm-live-dot")
            self._status_lbl.remove_css_class("erm-err-text")
            if snap.status == "playing":
                self._status_lbl.add_css_class("erm-live-dot")
                self._status_lbl.set_text(f"● {_('LIVE')}" + (f" · {qual}" if qual else ""))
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

            if snap.stream_title:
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
        self._mute_btn.set_label("󰖁" if snap.muted or snap.volume == 0 else "󰕾")
        self._syncing_volume = True
        if abs(self._vol_scale.get_value() - shown_vol) >= 0.5:
            self._vol_scale.set_value(shown_vol)
        self._vol_lbl.set_text(f"{shown_vol}%")
        self._syncing_volume = False
