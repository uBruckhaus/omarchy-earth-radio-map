"""Collapsible right Station Drawer (cluster / continent / search / category list)."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.i18n import _
from radio.station import RadioStation

MAX_VISIBLE_ROWS = 120


def _monogram(st: RadioStation) -> str:
    if st.country_code:
        return st.country_code[:2]
    words = [w for w in st.display_name.split() if w and w[0].isalnum()]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    if words:
        return words[0][:2].upper()
    return "FM"


MIN_WIDTH = 220  # narrowest the column can be dragged


class StationDrawer(Gtk.Box):
    def __init__(
        self,
        *,
        on_play: Callable[[RadioStation], None],
        on_focus: Callable[[RadioStation], None],
        on_toggle_favorite: Callable[[RadioStation], None],
        on_clear_cluster: Callable[[], None],
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("erm-drawer")
        self.set_size_request(MIN_WIDTH, -1)

        self._on_play = on_play
        self._on_focus = on_focus
        self._on_toggle_favorite = on_toggle_favorite
        self._on_clear_cluster = on_clear_cluster

        self._stations: list[RadioStation] = []
        self._fav_uuids: set[str] = set()
        self._active_uuid: str | None = None
        self._is_cluster_mode = False

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.set_margin_top(10)
        hdr.set_margin_start(12)
        hdr.set_margin_end(10)

        self._title_lbl = Gtk.Label(label=_("STATIONS"))
        self._title_lbl.add_css_class("erm-section-title")
        self._title_lbl.set_xalign(0.0)
        self._title_lbl.set_hexpand(True)
        self._title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        hdr.append(self._title_lbl)

        self._count_lbl = Gtk.Label(label="0")
        self._count_lbl.add_css_class("erm-station-meta")
        hdr.append(self._count_lbl)

        self._clear_btn = Gtk.Button(label=_("All"))
        self._clear_btn.add_css_class("erm-chip")
        self._clear_btn.set_tooltip_text(_("Clear selected cluster"))
        self._clear_btn.set_visible(False)
        self._clear_btn.connect("clicked", lambda _b: self._on_clear_cluster())
        hdr.append(self._clear_btn)

        if on_hide is not None:
            hide_btn = Gtk.Button(label="›")
            hide_btn.add_css_class("erm-collapse-btn")
            hide_btn.set_tooltip_text(_("Hide station list"))
            hide_btn.connect("clicked", lambda _b: on_hide())
            hdr.append(hide_btn)
        self.append(hdr)

        # Scrolled station list
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._list_box.set_margin_bottom(8)
        scroller.set_child(self._list_box)
        self.append(scroller)

    def set_stations(
        self,
        title: str,
        stations: list[RadioStation],
        *,
        favorite_uuids: set[str],
        active_uuid: str | None,
        is_cluster: bool = False,
    ) -> None:
        self._title_lbl.set_text(title.upper())
        self._stations = list(stations)
        self._fav_uuids = set(favorite_uuids)
        self._active_uuid = active_uuid
        self._is_cluster_mode = is_cluster
        self._count_lbl.set_text(str(len(self._stations)))
        self._clear_btn.set_visible(is_cluster)
        self._rebuild()

    def update_state(self, *, favorite_uuids: set[str], active_uuid: str | None) -> None:
        new_favs = set(favorite_uuids)
        if new_favs == self._fav_uuids and active_uuid == self._active_uuid:
            return
        self._fav_uuids = new_favs
        self._active_uuid = active_uuid
        self._rebuild()

    def _rebuild(self) -> None:
        child = self._list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list_box.remove(child)
            child = nxt

        if not self._stations:
            empty = Gtk.Label(label=_("No stations match the current filter."))
            empty.add_css_class("erm-station-meta")
            empty.set_wrap(True)
            empty.set_margin_top(28)
            empty.set_margin_start(14)
            empty.set_margin_end(14)
            self._list_box.append(empty)
            return

        shown = self._stations[:MAX_VISIBLE_ROWS]
        for st in shown:
            self._list_box.append(self._build_row(st))

        remaining = len(self._stations) - len(shown)
        if remaining > 0:
            more = Gtk.Label(label=_("+{0} more stations — zoom in or filter to narrow").format(remaining))
            more.add_css_class("erm-station-meta")
            more.set_wrap(True)
            more.set_margin_top(8)
            more.set_margin_bottom(10)
            more.set_margin_start(12)
            more.set_margin_end(12)
            self._list_box.append(more)

    def _build_row(self, st: RadioStation) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-row")
        if self._active_uuid == st.uuid:
            row.add_css_class("active")

        # Monogram / country code badge (zero remote favicon SSRF!)
        badge = Gtk.Label(label="")
        badge.set_text(_monogram(st))
        badge.add_css_class("erm-monogram")
        badge.set_valign(Gtk.Align.CENTER)
        row.append(badge)

        # Station details
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)

        name_lbl = Gtk.Label(label="")
        name_lbl.set_text(st.display_name)
        name_lbl.add_css_class("erm-station-name")
        name_lbl.set_xalign(0.0)
        name_lbl.set_hexpand(True)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_width_chars(6)
        info.append(name_lbl)

        sub_parts = [p for p in (st.location_label, st.quality_label) if p]
        if sub_parts:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(" · ".join(sub_parts))
            meta_lbl.add_css_class("erm-station-meta")
            meta_lbl.set_xalign(0.0)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_lbl.set_width_chars(6)
            info.append(meta_lbl)

        if st.tags:
            tags_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            for tag in st.tags[:3]:
                t_lbl = Gtk.Label(label="")
                t_lbl.set_text(tag[:18])
                t_lbl.add_css_class("erm-tag-badge")
                # Shrinks to a few letters when the column is dragged narrow
                t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                t_lbl.set_width_chars(min(len(tag), 4))
                tags_box.append(t_lbl)
            info.append(tags_box)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y, s=st: self._on_play(s))
        info.add_controller(click)
        row.append(info)

        # Focus pin button
        if st.has_geo:
            pin_btn = Gtk.Button(label="⌖")
            pin_btn.add_css_class("erm-icon-btn")
            pin_btn.set_valign(Gtk.Align.CENTER)
            pin_btn.set_tooltip_text(_("Show on map"))
            pin_btn.connect("clicked", lambda _b, s=st: self._on_focus(s))
            row.append(pin_btn)

        # Star button
        is_fav = st.uuid in self._fav_uuids
        star_btn = Gtk.Button(label="★" if is_fav else "☆")
        star_btn.add_css_class("erm-icon-btn")
        if is_fav:
            star_btn.add_css_class("active")
        star_btn.set_valign(Gtk.Align.CENTER)
        star_btn.set_tooltip_text(_("Remove favorite") if is_fav else _("Add to favorites"))
        star_btn.connect("clicked", lambda _b, s=st: self._on_toggle_favorite(s))
        row.append(star_btn)
        return row
