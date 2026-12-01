"""Collapsible left Favorites & Recently Played sidebar (slots 1-9, search, reorder, rename, undo)."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.categories import normalize_search_text
from radio.i18n import _
from radio.station import RadioStation, is_safe_stream_url
from radio.stores import HistoryEntry

from .input_guard import guard_text_field


MIN_WIDTH = 180  # narrowest the column can be dragged
UNDO_AUTO_DISMISS_MS = 7000


class FavoritesPanel(Gtk.Box):
    def __init__(
        self,
        *,
        on_play: Callable[[RadioStation], None],
        on_focus: Callable[[RadioStation], None],
        on_remove: Callable[[str], None],
        on_rename: Callable[[str, str], None],
        on_move: Callable[[int, int], None],
        on_undo: Callable[[], None],
        on_toggle_favorite: Callable[[RadioStation], None] | None = None,
        on_clear_history: Callable[[], None] | None = None,
        on_open_website: Callable[[RadioStation], None] | None = None,
        on_copy_stream_url: Callable[[RadioStation], None] | None = None,
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("erm-sidebar")
        self.set_size_request(MIN_WIDTH, -1)

        self._on_play = on_play
        self._on_focus = on_focus
        self._on_remove = on_remove
        self._on_rename = on_rename
        self._on_move = on_move
        self._on_undo = on_undo
        self._on_toggle_favorite = on_toggle_favorite
        self._on_clear_history = on_clear_history
        self._on_open_website = on_open_website
        self._on_copy_stream_url = on_copy_stream_url

        self._favorites: list[RadioStation] = []
        self._fav_uuids: set[str] = set()
        self._history: list[HistoryEntry] = []
        self._active_uuid: str | None = None
        self._query = ""
        self._tab = "favorites"  # favorites | recent
        self._undo_timer_id: int = 0

        # Header: Segmented Favorites | Recent toggle + count + clear/hide
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.set_margin_top(10)
        hdr.set_margin_start(10)
        hdr.set_margin_end(10)

        seg = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        seg.add_css_class("erm-seg-bar")
        seg.set_hexpand(True)

        self._fav_tab_btn = Gtk.Button(label=_("Favorites"))
        self._fav_tab_btn.add_css_class("erm-seg-btn")
        self._fav_tab_btn.add_css_class("active")
        self._fav_tab_btn.set_hexpand(True)
        self._fav_tab_btn.set_focus_on_click(False)
        self._fav_tab_btn.connect("clicked", lambda _b: self._set_tab("favorites"))
        seg.append(self._fav_tab_btn)

        self._recent_tab_btn = Gtk.Button(label=_("Recent"))
        self._recent_tab_btn.add_css_class("erm-seg-btn")
        self._recent_tab_btn.set_hexpand(True)
        self._recent_tab_btn.set_focus_on_click(False)
        self._recent_tab_btn.connect("clicked", lambda _b: self._set_tab("recent"))
        seg.append(self._recent_tab_btn)
        hdr.append(seg)

        self._count_lbl = Gtk.Label(label="0")
        self._count_lbl.add_css_class("erm-station-meta")
        hdr.append(self._count_lbl)

        self._clear_hist_btn = Gtk.Button(label=_("Clear"))
        self._clear_hist_btn.add_css_class("erm-collapse-btn")
        self._clear_hist_btn.set_focus_on_click(False)
        self._clear_hist_btn.set_tooltip_text(_("Clear listening history"))
        self._clear_hist_btn.set_visible(False)
        self._clear_hist_btn.connect("clicked", lambda _b: self._on_clear_history() if self._on_clear_history else None)
        hdr.append(self._clear_hist_btn)

        if on_hide is not None:
            hide_btn = Gtk.Button(label="‹")
            hide_btn.add_css_class("erm-collapse-btn")
            hide_btn.set_focus_on_click(False)
            hide_btn.set_tooltip_text(_("Hide favorites"))
            hide_btn.connect("clicked", lambda _b: on_hide())
            hdr.append(hide_btn)
        self.append(hdr)

        # Filter search entry (shown in Favorites mode)
        self._search = Gtk.SearchEntry()
        self._search.add_css_class("erm-search")
        self._search.set_placeholder_text(_("Filter favorites…"))
        self._search.set_margin_start(10)
        self._search.set_margin_end(10)
        self._search.connect("search-changed", self._on_search_changed)
        guard_text_field(self._search, max_length=120)
        self.append(self._search)

        # Undo bar (hidden by default, auto-dismisses after 7s)
        self._undo_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._undo_bar.add_css_class("erm-undo-bar")
        self._undo_bar.set_margin_start(10)
        self._undo_bar.set_margin_end(10)
        self._undo_bar.set_visible(False)
        self._undo_lbl = Gtk.Label(label="")
        self._undo_lbl.set_xalign(0.0)
        self._undo_lbl.set_hexpand(True)
        self._undo_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._undo_lbl.add_css_class("erm-station-meta")
        self._undo_btn = Gtk.Button(label=_("Undo"))
        self._undo_btn.add_css_class("erm-btn")
        self._undo_btn.set_focus_on_click(False)
        self._undo_btn.connect("clicked", lambda _b: self._on_undo())
        self._undo_close_btn = Gtk.Button(label="✕")
        self._undo_close_btn.add_css_class("erm-collapse-btn")
        self._undo_close_btn.set_focus_on_click(False)
        self._undo_close_btn.connect("clicked", lambda _b: self.show_undo(None))
        self._undo_bar.append(self._undo_lbl)
        self._undo_bar.append(self._undo_btn)
        self._undo_bar.append(self._undo_close_btn)
        self.append(self._undo_bar)

        # Scrolled list
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._list_box.set_margin_bottom(8)
        scroller.set_child(self._list_box)
        self.append(scroller)

    def _set_tab(self, tab: str) -> None:
        if tab == self._tab:
            return
        self._tab = tab
        if tab == "favorites":
            self._fav_tab_btn.add_css_class("active")
            self._recent_tab_btn.remove_css_class("active")
            self._search.set_visible(True)
        else:
            self._recent_tab_btn.add_css_class("active")
            self._fav_tab_btn.remove_css_class("active")
            self._search.set_visible(False)
        self._sync_header_count()
        self._rebuild()

    def _sync_header_count(self) -> None:
        if self._tab == "favorites":
            self._count_lbl.set_text(str(len(self._favorites)))
            self._clear_hist_btn.set_visible(False)
        else:
            self._count_lbl.set_text(str(len(self._history)))
            self._clear_hist_btn.set_visible(bool(self._history) and self._on_clear_history is not None)

    def has_search_focus(self) -> bool:
        return self._search.has_focus() or (
            self._search.get_focus_child() is not None
        )

    def clear_search_or_unfocus(self) -> bool:
        if not self.has_search_focus():
            return False
        if self._search.get_text():
            self._search.set_text("")
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            root.set_focus(None)
        return True

    def set_favorites(self, items: list[RadioStation], active_uuid: str | None) -> None:
        self._favorites = list(items)
        self._fav_uuids = {s.uuid for s in self._favorites}
        self._active_uuid = active_uuid
        self._sync_header_count()
        self._rebuild()

    def set_history(self, items: list[HistoryEntry], active_uuid: str | None) -> None:
        self._history = list(items)
        self._active_uuid = active_uuid
        self._sync_header_count()
        if self._tab == "recent":
            self._rebuild()

    def set_active_uuid(self, active_uuid: str | None) -> None:
        if active_uuid == self._active_uuid:
            return
        self._active_uuid = active_uuid
        self._rebuild()

    def show_undo(self, station_name: str | None) -> None:
        if self._undo_timer_id:
            GLib.source_remove(self._undo_timer_id)
            self._undo_timer_id = 0
        if station_name:
            self._undo_lbl.set_text(_("Removed {0}").format(station_name))
            self._undo_bar.set_visible(True)
            self._undo_timer_id = GLib.timeout_add(UNDO_AUTO_DISMISS_MS, self._on_undo_timeout)
        else:
            self._undo_bar.set_visible(False)

    def _on_undo_timeout(self) -> bool:
        self._undo_timer_id = 0
        self._undo_bar.set_visible(False)
        return False

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._query = normalize_search_text(entry.get_text())
        self._rebuild()

    def _rebuild(self) -> None:
        child = self._list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list_box.remove(child)
            child = nxt

        if self._tab == "recent":
            if not self._history:
                self._append_empty(_("Stations you listen to will appear here."))
                return
            for entry in self._history:
                self._list_box.append(self._build_recent_row(entry))
            return

        tokens = [t for t in self._query.split() if t]
        shown = 0
        for idx, st in enumerate(self._favorites):
            if tokens and not all(tok in st.search_index for tok in tokens):
                continue
            shown += 1
            self._list_box.append(self._build_fav_row(idx, st))

        if shown == 0:
            self._append_empty(
                _("Star any station to pin it here.\nKeys 1–9 play your top slots.")
                if not self._favorites
                else _("No matching favorites")
            )

    def _append_empty(self, text: str) -> None:
        empty = Gtk.Label(label=text)
        empty.add_css_class("erm-station-meta")
        empty.set_wrap(True)
        empty.set_xalign(0.5)
        empty.set_justify(Gtk.Justification.CENTER)
        empty.set_margin_top(28)
        empty.set_margin_start(14)
        empty.set_margin_end(14)
        self._list_box.append(empty)

    def _build_fav_row(self, idx: int, st: RadioStation) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        row.add_css_class("erm-row")
        if self._active_uuid == st.uuid:
            row.add_css_class("active")

        # Clickable region covering slot badge + text info
        click_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        click_area.set_hexpand(True)
        click_area.set_cursor_from_name("pointer")

        if idx < 9:
            slot = Gtk.Label(label=str(idx + 1))
            slot.add_css_class("erm-slot-badge")
            slot.set_valign(Gtk.Align.CENTER)
            slot.set_tooltip_text(_("Press {0} to play").format(idx + 1))
            click_area.append(slot)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        name_lbl = Gtk.Label(label="")
        name_lbl.set_text(st.display_name)
        name_lbl.add_css_class("erm-station-name")
        name_lbl.set_xalign(0.0)
        name_lbl.set_hexpand(True)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_width_chars(6)
        info.append(name_lbl)

        meta_text = st.location_label or st.quality_label
        if meta_text:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(meta_text)
            meta_lbl.add_css_class("erm-station-meta")
            meta_lbl.set_xalign(0.0)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_lbl.set_width_chars(6)
            info.append(meta_lbl)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y, s=st: self._on_play(s))
        click_area.add_controller(click)
        click_area.append(info)
        row.append(click_area)

        menu_btn = Gtk.MenuButton()
        menu_btn.set_icon_name("view-more-symbolic")
        menu_btn.add_css_class("erm-icon-btn")
        menu_btn.set_focus_on_click(False)
        menu_btn.set_valign(Gtk.Align.CENTER)
        menu_btn.set_tooltip_text(_("Favorite options"))
        menu_btn.set_popover(self._build_fav_popover(idx, st))
        row.append(menu_btn)
        return row

    def _build_recent_row(self, entry: HistoryEntry) -> Gtk.Widget:
        st = entry.station
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        row.add_css_class("erm-row")
        if self._active_uuid == st.uuid:
            row.add_css_class("active")

        click_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        click_area.set_hexpand(True)
        click_area.set_cursor_from_name("pointer")

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        name_lbl = Gtk.Label(label="")
        name_lbl.set_text(st.display_name)
        name_lbl.add_css_class("erm-station-name")
        name_lbl.set_xalign(0.0)
        name_lbl.set_hexpand(True)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_width_chars(6)
        info.append(name_lbl)

        sub_text = f"♪ {entry.last_title}" if entry.last_title else (st.location_label or st.quality_label)
        if sub_text:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(sub_text)
            meta_lbl.add_css_class("erm-station-meta")
            meta_lbl.set_xalign(0.0)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_lbl.set_width_chars(6)
            if entry.last_title:
                meta_lbl.set_tooltip_text(entry.last_title)
            info.append(meta_lbl)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y, s=st: self._on_play(s))
        click_area.add_controller(click)
        click_area.append(info)
        row.append(click_area)

        if self._on_toggle_favorite is not None:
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

        has_site = self._on_open_website is not None and is_safe_stream_url(st.homepage)
        has_copy = self._on_copy_stream_url is not None and is_safe_stream_url(st.stream_url)
        if st.has_geo or has_site or has_copy:
            menu_btn = Gtk.MenuButton()
            menu_btn.set_icon_name("view-more-symbolic")
            menu_btn.add_css_class("erm-icon-btn")
            menu_btn.set_focus_on_click(False)
            menu_btn.set_valign(Gtk.Align.CENTER)
            menu_btn.set_tooltip_text(_("Station options"))
            menu_btn.set_popover(self._build_recent_popover(st, has_site=has_site, has_copy=has_copy))
            row.append(menu_btn)
        return row

    def _build_recent_popover(self, st: RadioStation, *, has_site: bool, has_copy: bool) -> Gtk.Popover:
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

    def _build_fav_popover(self, idx: int, st: RadioStation) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def add_action(label: str, cb: Callable[[], None], enabled: bool = True) -> None:
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.set_sensitive(enabled)
            btn.connect("clicked", lambda _b: (pop.popdown(), cb()))
            box.append(btn)

        add_action(_("Show on map"), lambda: self._on_focus(st), enabled=st.has_geo)
        if self._on_open_website is not None and is_safe_stream_url(st.homepage):
            add_action(_("Open website"), lambda: self._on_open_website(st))
        if self._on_copy_stream_url is not None and is_safe_stream_url(st.stream_url):
            add_action(_("Copy stream URL"), lambda: self._on_copy_stream_url(st))
        add_action(_("Move up"), lambda: self._on_move(idx, idx - 1), enabled=idx > 0)
        add_action(
            _("Move down"),
            lambda: self._on_move(idx, idx + 1),
            enabled=idx + 1 < len(self._favorites),
        )

        # Inline nickname rename
        rename_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        entry = Gtk.Entry()
        entry.add_css_class("erm-search")
        entry.set_placeholder_text(_("Nickname…"))
        entry.set_text(st.custom_name)
        entry.set_width_chars(14)
        guard_text_field(entry, max_length=120)
        save_btn = Gtk.Button(label=_("Save"))
        save_btn.add_css_class("erm-btn")
        save_btn.set_focus_on_click(False)

        def do_rename(*_args) -> None:
            new_name = entry.get_text()
            pop.popdown()
            GLib.idle_add(self._on_rename, st.uuid, new_name)

        entry.connect("activate", do_rename)
        save_btn.connect("clicked", do_rename)
        rename_row.append(entry)
        rename_row.append(save_btn)
        box.append(rename_row)

        add_action(_("Remove"), lambda: self._on_remove(st.uuid))
        pop.set_child(box)
        return pop
