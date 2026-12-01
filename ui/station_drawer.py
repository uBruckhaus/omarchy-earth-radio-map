"""Collapsible right Station Drawer (cluster / continent / search / category list)."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.i18n import _
from radio.station import RadioStation, is_safe_stream_url

PAGE_SIZE = 120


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
        on_reset_filters: Callable[[], None] | None = None,
        on_open_website: Callable[[RadioStation], None] | None = None,
        on_copy_stream_url: Callable[[RadioStation], None] | None = None,
        on_sort_changed: Callable[[str], None] | None = None,
        on_hd_toggled: Callable[[bool], None] | None = None,
        on_exact_geo_toggled: Callable[[bool], None] | None = None,
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("erm-drawer")
        self.set_size_request(MIN_WIDTH, -1)

        self._on_play = on_play
        self._on_focus = on_focus
        self._on_toggle_favorite = on_toggle_favorite
        self._on_clear_cluster = on_clear_cluster
        self._on_reset_filters = on_reset_filters
        self._on_open_website = on_open_website
        self._on_copy_stream_url = on_copy_stream_url
        self._on_sort_changed = on_sort_changed
        self._on_hd_toggled = on_hd_toggled
        self._on_exact_geo_toggled = on_exact_geo_toggled

        self._stations: list[RadioStation] = []
        self._fav_uuids: set[str] = set()
        self._active_uuid: str | None = None
        self._is_cluster_mode = False
        self._searching = False
        self._has_filters = False
        self._hd_only = False
        self._exact_geo_only = False
        self._sort_ids = ("popular", "bitrate", "name", "nearest")
        self._syncing_controls = False
        self._visible_limit = PAGE_SIZE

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

        self._search_spinner = Gtk.Spinner()
        self._search_spinner.set_visible(False)
        hdr.append(self._search_spinner)

        self._count_lbl = Gtk.Label(label="0")
        self._count_lbl.add_css_class("erm-station-meta")
        hdr.append(self._count_lbl)

        self._clear_btn = Gtk.Button(label=_("All"))
        self._clear_btn.add_css_class("erm-chip")
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.set_tooltip_text(_("Clear selected cluster"))
        self._clear_btn.set_visible(False)
        self._clear_btn.connect("clicked", lambda _b: self._on_clear_cluster())
        hdr.append(self._clear_btn)

        if on_hide is not None:
            hide_btn = Gtk.Button(label="›")
            hide_btn.add_css_class("erm-collapse-btn")
            hide_btn.set_focus_on_click(False)
            hide_btn.set_tooltip_text(_("Hide station list"))
            hide_btn.connect("clicked", lambda _b: on_hide())
            hdr.append(hide_btn)
        self.append(hdr)

        # Compact sort + quality filter bar
        filter_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        filter_bar.set_margin_start(10)
        filter_bar.set_margin_end(10)

        self._sort_dd = Gtk.DropDown.new_from_strings(
            [_("Popular"), _("Bitrate"), _("A–Z"), _("Nearest")]
        )
        self._sort_dd.set_hexpand(True)
        self._sort_dd.set_tooltip_text(_("Sort station list"))
        self._sort_dd.connect("notify::selected", self._on_sort_dd_changed)
        filter_bar.append(self._sort_dd)

        self._hd_btn = Gtk.Button(label="HD")
        self._hd_btn.add_css_class("erm-chip")
        self._hd_btn.set_focus_on_click(False)
        self._hd_btn.set_tooltip_text(_("HD audio only (≥ 128 kbps)"))
        self._hd_btn.connect("clicked", self._on_hd_clicked)
        filter_bar.append(self._hd_btn)

        self._gps_btn = Gtk.Button(label="GPS")
        self._gps_btn.add_css_class("erm-chip")
        self._gps_btn.set_focus_on_click(False)
        self._gps_btn.set_tooltip_text(_("Exact GPS coordinates only (hide country estimates)"))
        self._gps_btn.connect("clicked", self._on_gps_clicked)
        filter_bar.append(self._gps_btn)
        self.append(filter_bar)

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
        searching: bool = False,
        has_filters: bool = False,
    ) -> None:
        self._title_lbl.set_text(title.upper())
        self._stations = list(stations)
        self._fav_uuids = set(favorite_uuids)
        self._active_uuid = active_uuid
        self._is_cluster_mode = is_cluster
        self._searching = searching
        self._has_filters = has_filters
        self._visible_limit = PAGE_SIZE
        self._count_lbl.set_text(str(len(self._stations)))
        self._clear_btn.set_visible(is_cluster)
        self._search_spinner.set_visible(searching)
        if searching:
            self._search_spinner.start()
        else:
            self._search_spinner.stop()
        self._rebuild()

    def _on_sort_dd_changed(self, dd: Gtk.DropDown, _pspec) -> None:
        if self._syncing_controls or self._on_sort_changed is None:
            return
        idx = int(dd.get_selected())
        if 0 <= idx < len(self._sort_ids):
            self._on_sort_changed(self._sort_ids[idx])

    def _on_hd_clicked(self, _btn: Gtk.Button) -> None:
        self._hd_only = not self._hd_only
        self._sync_filter_chips()
        if self._on_hd_toggled is not None:
            self._on_hd_toggled(self._hd_only)

    def _on_gps_clicked(self, _btn: Gtk.Button) -> None:
        self._exact_geo_only = not self._exact_geo_only
        self._sync_filter_chips()
        if self._on_exact_geo_toggled is not None:
            self._on_exact_geo_toggled(self._exact_geo_only)

    def sync_quality_filters(self, *, sort_by: str, hd_only: bool, exact_geo_only: bool) -> None:
        self._syncing_controls = True
        if sort_by in self._sort_ids:
            self._sort_dd.set_selected(self._sort_ids.index(sort_by))
        self._hd_only = bool(hd_only)
        self._exact_geo_only = bool(exact_geo_only)
        self._sync_filter_chips()
        self._syncing_controls = False

    def _sync_filter_chips(self) -> None:
        if self._hd_only:
            self._hd_btn.add_css_class("active")
        else:
            self._hd_btn.remove_css_class("active")
        if self._exact_geo_only:
            self._gps_btn.add_css_class("active")
        else:
            self._gps_btn.remove_css_class("active")

    def update_state(self, *, favorite_uuids: set[str], active_uuid: str | None) -> None:
        new_favs = set(favorite_uuids)
        if new_favs == self._fav_uuids and active_uuid == self._active_uuid:
            return
        self._fav_uuids = new_favs
        self._active_uuid = active_uuid
        self._rebuild()

    def _load_more(self) -> None:
        self._visible_limit += PAGE_SIZE
        self._rebuild()

    def _rebuild(self) -> None:
        child = self._list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list_box.remove(child)
            child = nxt

        if not self._stations:
            empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            empty_box.set_halign(Gtk.Align.CENTER)
            empty_box.set_margin_top(28)
            empty_box.set_margin_start(14)
            empty_box.set_margin_end(14)

            if self._searching:
                sp = Gtk.Spinner()
                sp.set_size_request(20, 20)
                sp.start()
                empty_box.append(sp)
                lbl = Gtk.Label(label=_("Searching Radio Browser…"))
            else:
                lbl = Gtk.Label(label=_("No stations match the current filter."))
            lbl.add_css_class("erm-station-meta")
            lbl.set_wrap(True)
            lbl.set_justify(Gtk.Justification.CENTER)
            empty_box.append(lbl)

            if not self._searching and self._has_filters and self._on_reset_filters is not None:
                reset_btn = Gtk.Button(label=_("Reset filters"))
                reset_btn.add_css_class("erm-btn")
                reset_btn.set_focus_on_click(False)
                reset_btn.set_halign(Gtk.Align.CENTER)
                reset_btn.connect("clicked", lambda _b: self._on_reset_filters())
                empty_box.append(reset_btn)

            self._list_box.append(empty_box)
            return

        shown = self._stations[: self._visible_limit]
        for st in shown:
            self._list_box.append(self._build_row(st))

        remaining = len(self._stations) - len(shown)
        if remaining > 0:
            batch = min(PAGE_SIZE, remaining)
            more_btn = Gtk.Button(label=_("Show {0} more ({1} left)").format(batch, remaining))
            more_btn.add_css_class("erm-btn")
            more_btn.set_focus_on_click(False)
            more_btn.set_margin_top(8)
            more_btn.set_margin_bottom(10)
            more_btn.set_margin_start(12)
            more_btn.set_margin_end(12)
            more_btn.connect("clicked", lambda _b: self._load_more())
            self._list_box.append(more_btn)

    def _build_row(self, st: RadioStation) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-row")
        if self._active_uuid == st.uuid:
            row.add_css_class("active")

        # Clickable region covering monogram badge + station details
        click_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        click_area.set_hexpand(True)
        click_area.set_cursor_from_name("pointer")

        badge = Gtk.Label(label="")
        badge.set_text(_monogram(st))
        badge.add_css_class("erm-monogram")
        badge.set_valign(Gtk.Align.CENTER)
        click_area.append(badge)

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
                t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                t_lbl.set_width_chars(min(len(tag), 4))
                tags_box.append(t_lbl)
            info.append(tags_box)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y, s=st: self._on_play(s))
        click_area.add_controller(click)
        click_area.append(info)
        row.append(click_area)

        # Star button
        is_fav = st.uuid in self._fav_uuids
        star_btn = Gtk.Button(label="★" if is_fav else "☆")
        star_btn.add_css_class("erm-icon-btn")
        if is_fav:
            star_btn.add_css_class("active")
        star_btn.set_focus_on_click(False)
        star_btn.set_valign(Gtk.Align.CENTER)
        star_btn.set_tooltip_text(_("Remove favorite") if is_fav else _("Add to favorites"))
        star_btn.connect("clicked", lambda _b, s=st: self._on_toggle_favorite(s))
        row.append(star_btn)

        # Station options menu (Show on map, Open website, Copy stream URL)
        has_site = self._on_open_website is not None and is_safe_stream_url(st.homepage)
        has_copy = self._on_copy_stream_url is not None and is_safe_stream_url(st.stream_url)
        if st.has_geo or has_site or has_copy:
            menu_btn = Gtk.MenuButton()
            menu_btn.set_icon_name("view-more-symbolic")
            menu_btn.add_css_class("erm-icon-btn")
            menu_btn.set_focus_on_click(False)
            menu_btn.set_valign(Gtk.Align.CENTER)
            menu_btn.set_tooltip_text(_("Station options"))
            menu_btn.set_popover(self._build_station_popover(st, has_site=has_site, has_copy=has_copy))
            row.append(menu_btn)
        return row

    def _build_station_popover(self, st: RadioStation, *, has_site: bool, has_copy: bool) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def add_action(label: str, cb: Callable[[], None]) -> None:
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b: (pop.popdown(), cb()))
            box.append(btn)

        if st.has_geo:
            add_action(_("Show on map"), lambda: self._on_focus(st))
        if has_site and self._on_open_website is not None:
            add_action(_("Open website"), lambda: self._on_open_website(st))
        if has_copy and self._on_copy_stream_url is not None:
            add_action(_("Copy stream URL"), lambda: self._on_copy_stream_url(st))
        pop.set_child(box)
        return pop
