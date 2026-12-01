"""Bottom Now Playing transport bar with ICY track title, codec/bitrate, and volume."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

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
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("erm-now-bar")

        self._on_volume_changed = on_volume_changed
        self._syncing_volume = False

        # Left: clickable station & ICY metadata
        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        info_box.set_hexpand(True)

        self._badge = Gtk.Label(label="FM")
        self._badge.add_css_class("erm-monogram")
        self._badge.set_valign(Gtk.Align.CENTER)
        info_box.append(self._badge)

        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text_col.set_hexpand(True)
        text_col.set_valign(Gtk.Align.CENTER)

        top_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._station_lbl = Gtk.Label(label=_("Pick any radio beacon to listen"))
        self._station_lbl.add_css_class("erm-station-name")
        self._station_lbl.set_xalign(0.0)
        self._station_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._station_lbl.set_max_width_chars(36)
        top_line.append(self._station_lbl)

        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.add_css_class("erm-station-meta")
        top_line.append(self._status_lbl)
        text_col.append(top_line)

        self._track_lbl = Gtk.Label(label=_("Click a station on the 3D Atlas or OpenStreetMap"))
        self._track_lbl.add_css_class("erm-station-meta")
        self._track_lbl.set_xalign(0.0)
        self._track_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._track_lbl.set_max_width_chars(56)
        text_col.append(self._track_lbl)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y: on_focus_station())
        info_box.add_controller(click)
        info_box.append(text_col)
        self.append(info_box)

        # Center: transport controls
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls.set_valign(Gtk.Align.CENTER)

        self._fav_btn = Gtk.Button(label="☆")
        self._fav_btn.add_css_class("erm-icon-btn")
        self._fav_btn.set_tooltip_text(_("Favorite (F)"))
        self._fav_btn.connect("clicked", lambda _b: on_toggle_favorite())
        controls.append(self._fav_btn)

        self._play_btn = Gtk.Button(label="▶")
        self._play_btn.add_css_class("erm-btn")
        self._play_btn.set_tooltip_text(_("Play / Pause (Space)"))
        self._play_btn.connect("clicked", lambda _b: on_toggle_play())
        controls.append(self._play_btn)

        self._stop_btn = Gtk.Button(label="■")
        self._stop_btn.add_css_class("erm-icon-btn")
        self._stop_btn.set_tooltip_text(_("Stop"))
        self._stop_btn.connect("clicked", lambda _b: on_stop())
        controls.append(self._stop_btn)

        self._surprise_btn = Gtk.Button(label=_("Surprise me"))
        self._surprise_btn.add_css_class("erm-btn")
        self._surprise_btn.set_tooltip_text(_("Tune to a random station"))
        self._surprise_btn.connect("clicked", lambda _b: on_surprise())
        controls.append(self._surprise_btn)
        self.append(controls)

        # Right: Mute + Volume slider
        vol_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        vol_box.set_valign(Gtk.Align.CENTER)

        self._mute_btn = Gtk.Button(label="󰕾")
        self._mute_btn.add_css_class("erm-icon-btn")
        self._mute_btn.set_tooltip_text(_("Mute / Unmute"))
        self._mute_btn.connect("clicked", lambda _b: on_toggle_mute())
        vol_box.append(self._mute_btn)

        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_size_request(95, -1)
        self._vol_scale.set_value(75)
        self._vol_scale.connect("value-changed", self._on_scale_changed)
        vol_box.append(self._vol_scale)

        self._vol_lbl = Gtk.Label(label="75%")
        self._vol_lbl.add_css_class("erm-station-meta")
        self._vol_lbl.set_width_chars(4)
        vol_box.append(self._vol_lbl)
        self.append(vol_box)

    def _on_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing_volume:
            return
        val = int(round(scale.get_value()))
        self._vol_lbl.set_text(f"{val}%")
        self._on_volume_changed(val)

    def update(self, snap: PlaybackSnapshot, *, is_favorite: bool) -> None:
        st = snap.station
        if st is None:
            self._badge.set_text("FM")
            self._station_lbl.set_text(_("Pick any radio beacon to listen"))
            self._track_lbl.set_text(_("Click a station on the 3D Atlas or OpenStreetMap"))
            self._status_lbl.set_text("")
            self._fav_btn.set_sensitive(False)
            self._play_btn.set_sensitive(False)
            self._stop_btn.set_sensitive(False)
        else:
            self._badge.set_text(st.country_code[:2] if st.country_code else "FM")
            self._station_lbl.set_text(st.display_name)
            self._fav_btn.set_sensitive(True)
            self._play_btn.set_sensitive(True)
            self._stop_btn.set_sensitive(snap.status != "stopped")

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
            elif loc:
                self._track_lbl.set_text(loc)
            else:
                self._track_lbl.set_text(qual or _("Live radio"))

        # Play/pause button
        self._play_btn.remove_css_class("playing")
        if snap.is_active:
            self._play_btn.set_label("❚❚")
            self._play_btn.add_css_class("playing")
        else:
            self._play_btn.set_label("▶")

        # Favorite star
        self._fav_btn.set_label("★" if is_favorite else "☆")
        if is_favorite:
            self._fav_btn.add_css_class("active")
        else:
            self._fav_btn.remove_css_class("active")

        # Mute & volume
        self._mute_btn.set_label("󰖁" if snap.muted or snap.volume == 0 else "󰕾")
        self._syncing_volume = True
        self._vol_scale.set_value(snap.volume)
        self._vol_lbl.set_text(f"{snap.volume}%")
        self._syncing_volume = False
