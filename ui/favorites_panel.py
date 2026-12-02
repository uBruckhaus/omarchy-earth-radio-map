"""Collapsible left Favorites, Recently Played & Songs I Heard sidebar with Mood Collections & DnD."""

from __future__ import annotations

import datetime
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from radio.categories import normalize_search_text
from radio.i18n import _
from radio.station import RadioStation, is_safe_stream_url
from radio.stores import HistoryEntry, SongLogEntry
from radio.topic_search import AudioContribution, format_duration, is_safe_https_url

from .input_guard import guard_text_field


MIN_WIDTH = 196  # narrowest the column can be dragged
UNDO_AUTO_DISMISS_MS = 7000
# 9999-12-30 23:59:59 UTC: local time stays inside year 9999 for every UTC offset (+14 h max)
MAX_HEARD_AT = 253402214399


def heard_time_label(heard_at: int) -> str:
    """Local HH:MM of a songs-heard timestamp, "" for 0 or one the platform cannot convert."""
    if heard_at <= 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(min(heard_at, MAX_HEARD_AT)).strftime("%H:%M")
    except (ValueError, OverflowError, OSError):
        return ""


class FavoritesPanel(Gtk.Box):
    def __init__(
        self,
        *,
        on_play: Callable[[RadioStation], None],
        on_focus: Callable[[RadioStation], None],
        on_remove: Callable[[str], None],
        on_rename: Callable[[str, str], None],
        on_set_group: Callable[[str, str], None] | None = None,
        on_move: Callable[[int, int], None],
        on_undo: Callable[[], None],
        on_toggle_favorite: Callable[[RadioStation], None] | None = None,
        on_clear_history: Callable[[], None] | None = None,
        on_clear_songs: Callable[[], None] | None = None,
        on_export_songs: Callable[[], None] | None = None,
        on_copy_song: Callable[[str], None] | None = None,
        on_lookup_song: Callable[[str, str], None] | None = None,
        on_add_custom: Callable[[], None] | None = None,
        on_import_playlist: Callable[[], None] | None = None,
        on_export_m3u: Callable[[], None] | None = None,
        on_export_json: Callable[[], None] | None = None,
        on_sync_maprisma: Callable[[], None] | None = None,
        on_open_website: Callable[[RadioStation], None] | None = None,
        on_copy_stream_url: Callable[[RadioStation], None] | None = None,
        on_play_contribution: Callable[[AudioContribution], None] | None = None,
        on_remove_queue: Callable[[str], None] | None = None,
        on_clear_queue: Callable[[], None] | None = None,
        on_open_contribution_website: Callable[[str], None] | None = None,
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("erm-sidebar")
        self.set_size_request(MIN_WIDTH, -1)

        self._on_play = on_play
        self._on_focus = on_focus
        self._on_remove = on_remove
        self._on_rename = on_rename
        self._on_set_group = on_set_group
        self._on_move = on_move
        self._on_undo = on_undo
        self._on_toggle_favorite = on_toggle_favorite
        self._on_clear_history = on_clear_history
        self._on_clear_songs = on_clear_songs
        self._on_export_songs = on_export_songs
        self._on_copy_song = on_copy_song
        self._on_lookup_song = on_lookup_song
        self._on_add_custom = on_add_custom
        self._on_import_playlist = on_import_playlist
        self._on_export_m3u = on_export_m3u
        self._on_export_json = on_export_json
        self._on_sync_maprisma = on_sync_maprisma
        self._on_open_website = on_open_website
        self._on_copy_stream_url = on_copy_stream_url
        self._on_play_contribution = on_play_contribution
        self._on_remove_queue = on_remove_queue
        self._on_clear_queue = on_clear_queue
        self._on_open_contribution_website = on_open_contribution_website

        self._favorites: list[RadioStation] = []
        self._fav_uuids: set[str] = set()
        self._history: list[HistoryEntry] = []
        self._songs: list[SongLogEntry] = []
        self._queue: list[AudioContribution] = []
        self._active_uuid: str | None = None
        self._active_contribution_id: str | None = None
        self._query = ""
        self._active_group = ""  # "" = All
        self._tab = "favorites"  # favorites | recent | songs | queue
        self._undo_timer_id: int = 0

        # Header row 1: 3-way segmented bar + hide button
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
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

        self._songs_tab_btn = Gtk.Button(label=_("Songs"))
        self._songs_tab_btn.add_css_class("erm-seg-btn")
        self._songs_tab_btn.set_hexpand(True)
        self._songs_tab_btn.set_focus_on_click(False)
        self._songs_tab_btn.connect("clicked", lambda _b: self._set_tab("songs"))
        seg.append(self._songs_tab_btn)

        self._queue_tab_btn = Gtk.Button(label=_("Queue"))
        self._queue_tab_btn.add_css_class("erm-seg-btn")
        self._queue_tab_btn.set_hexpand(True)
        self._queue_tab_btn.set_focus_on_click(False)
        self._queue_tab_btn.connect("clicked", lambda _b: self._set_tab("queue"))
        seg.append(self._queue_tab_btn)
        hdr.append(seg)

        if on_hide is not None:
            hide_btn = Gtk.Button(label="‹")
            hide_btn.add_css_class("erm-collapse-btn")
            hide_btn.set_focus_on_click(False)
            hide_btn.set_tooltip_text(_("Hide favorites"))
            hide_btn.connect("clicked", lambda _b: on_hide())
            hdr.append(hide_btn)
        self.append(hdr)

        # Action toolbar row (count + tab-specific buttons: +, Import/Export, Export CSV, Clear)
        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        act_row.set_margin_start(12)
        act_row.set_margin_end(10)

        self._count_lbl = Gtk.Label(label="0")
        self._count_lbl.add_css_class("erm-station-meta")
        self._count_lbl.set_xalign(0.0)
        self._count_lbl.set_hexpand(True)
        act_row.append(self._count_lbl)

        self._add_btn = Gtk.Button(label="+")
        self._add_btn.add_css_class("erm-collapse-btn")
        self._add_btn.set_focus_on_click(False)
        self._add_btn.set_tooltip_text(_("Add custom stream"))
        self._add_btn.set_visible(on_add_custom is not None)
        self._add_btn.connect("clicked", lambda _b: self._on_add_custom() if self._on_add_custom else None)
        act_row.append(self._add_btn)

        self._fav_io_btn = Gtk.MenuButton()
        self._fav_io_btn.set_icon_name("view-more-symbolic")
        self._fav_io_btn.add_css_class("erm-collapse-btn")
        self._fav_io_btn.set_focus_on_click(False)
        self._fav_io_btn.set_tooltip_text(_("Import / Export favorites"))
        self._fav_io_btn.set_popover(self._build_favorites_io_popover())
        act_row.append(self._fav_io_btn)

        self._export_songs_btn = Gtk.Button(label=_("Export"))
        self._export_songs_btn.add_css_class("erm-collapse-btn")
        self._export_songs_btn.set_focus_on_click(False)
        self._export_songs_btn.set_tooltip_text(_("Export song log as CSV"))
        self._export_songs_btn.set_visible(False)
        self._export_songs_btn.connect("clicked", lambda _b: self._on_export_songs() if self._on_export_songs else None)
        act_row.append(self._export_songs_btn)

        self._clear_btn = Gtk.Button(label=_("Clear"))
        self._clear_btn.add_css_class("erm-collapse-btn")
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.set_visible(False)
        self._clear_btn.connect("clicked", self._on_clear_clicked)
        act_row.append(self._clear_btn)
        self.append(act_row)

        # Mood Collections / Group filter strip (visible when favorites have groups)
        self._groups_scroll = Gtk.ScrolledWindow()
        self._groups_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._groups_scroll.set_margin_start(10)
        self._groups_scroll.set_margin_end(10)
        self._groups_scroll.set_visible(False)
        self._groups_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._groups_scroll.set_child(self._groups_box)
        self.append(self._groups_scroll)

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

    def _build_favorites_io_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def add_item(label: str, cb: Callable[[], None] | None) -> None:
            if cb is None:
                return
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b: (pop.popdown(), cb()))
            box.append(btn)

        add_item(_("Add custom stream…"), self._on_add_custom)
        add_item(_("Import playlist (M3U/PLS/JSON)…"), self._on_import_playlist)
        add_item(_("Export favorites (.m3u)"), self._on_export_m3u)
        add_item(_("Export favorites (.json)"), self._on_export_json)
        add_item(_("Import from Maprisma Radio"), self._on_sync_maprisma)
        pop.set_child(box)
        return pop

    def _on_clear_clicked(self, _btn: Gtk.Button) -> None:
        if self._tab == "recent" and self._on_clear_history is not None:
            self._on_clear_history()
        elif self._tab == "songs" and self._on_clear_songs is not None:
            self._on_clear_songs()
        elif self._tab == "queue" and self._on_clear_queue is not None:
            self._on_clear_queue()

    def _set_tab(self, tab: str) -> None:
        if tab == self._tab:
            return
        self._tab = tab
        for name, btn in (
            ("favorites", self._fav_tab_btn),
            ("recent", self._recent_tab_btn),
            ("songs", self._songs_tab_btn),
            ("queue", self._queue_tab_btn),
        ):
            if name == tab:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._search.set_visible(tab == "favorites")
        self._sync_header_controls()
        self._rebuild_groups_bar()
        self._rebuild()

    def _sync_header_controls(self) -> None:
        if self._tab == "favorites":
            self._count_lbl.set_text(_("{0} favorites").format(len(self._favorites)))
            self._add_btn.set_visible(self._on_add_custom is not None)
            self._fav_io_btn.set_visible(True)
            self._export_songs_btn.set_visible(False)
            self._clear_btn.set_visible(False)
        elif self._tab == "recent":
            self._count_lbl.set_text(_("{0} recent").format(len(self._history)))
            self._add_btn.set_visible(False)
            self._fav_io_btn.set_visible(False)
            self._export_songs_btn.set_visible(False)
            self._clear_btn.set_tooltip_text(_("Clear listening history"))
            self._clear_btn.set_visible(bool(self._history) and self._on_clear_history is not None)
        elif self._tab == "queue":
            self._count_lbl.set_text(_("{0} queued").format(len(self._queue)))
            self._add_btn.set_visible(False)
            self._fav_io_btn.set_visible(False)
            self._export_songs_btn.set_visible(False)
            self._clear_btn.set_tooltip_text(_("Clear queue"))
            self._clear_btn.set_visible(bool(self._queue) and self._on_clear_queue is not None)
        else:
            self._count_lbl.set_text(_("{0} songs").format(len(self._songs)))
            self._add_btn.set_visible(False)
            self._fav_io_btn.set_visible(False)
            self._export_songs_btn.set_visible(bool(self._songs) and self._on_export_songs is not None)
            self._clear_btn.set_tooltip_text(_("Clear song log"))
            self._clear_btn.set_visible(bool(self._songs) and self._on_clear_songs is not None)

    def _rebuild_groups_bar(self) -> None:
        child = self._groups_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._groups_box.remove(child)
            child = nxt

        groups: list[str] = []
        for st in self._favorites:
            if st.group and st.group not in groups:
                groups.append(st.group)

        if self._active_group and self._active_group not in groups:
            self._active_group = ""

        if self._tab != "favorites" or not groups:
            self._groups_scroll.set_visible(False)
            return

        self._groups_scroll.set_visible(True)
        for grp, label in [("", _("All"))] + [(g, g) for g in groups]:
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-chip")
            if grp == self._active_group:
                btn.add_css_class("active")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, g=grp: self._select_group(g))
            self._groups_box.append(btn)

    def _select_group(self, group: str) -> None:
        self._active_group = group
        self._rebuild_groups_bar()
        self._rebuild()

    def has_search_focus(self) -> bool:
        return self._search.has_focus() or (self._search.get_focus_child() is not None)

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
        self._sync_header_controls()
        self._rebuild_groups_bar()
        self._rebuild()

    def set_history(self, items: list[HistoryEntry], active_uuid: str | None) -> None:
        self._history = list(items)
        self._active_uuid = active_uuid
        self._sync_header_controls()
        if self._tab == "recent":
            self._rebuild()

    def set_songs(self, items: list[SongLogEntry]) -> None:
        self._songs = list(items)
        self._sync_header_controls()
        if self._tab == "songs":
            self._rebuild()

    def set_queue(self, items: list[AudioContribution], active_contribution_id: str | None) -> None:
        self._queue = list(items)
        self._active_contribution_id = active_contribution_id
        self._sync_header_controls()
        if self._tab == "queue":
            self._rebuild()

    def set_active_uuid(self, active_uuid: str | None, *, active_contribution_id: str | None = None) -> None:
        changed = active_uuid != self._active_uuid or active_contribution_id != self._active_contribution_id
        if not changed:
            return
        self._active_uuid = active_uuid
        self._active_contribution_id = active_contribution_id
        if self._tab != "songs":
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

        if self._tab == "songs":
            if not self._songs:
                self._append_empty(_("Song titles heard on live radio will be logged here."))
                return
            for entry in self._songs:
                self._list_box.append(self._build_song_row(entry))
            return

        if self._tab == "queue":
            if not self._queue:
                self._append_empty(_("Save topic episodes to build your listening queue."))
                return
            for idx, item in enumerate(self._queue):
                self._list_box.append(self._build_queue_row(idx, item))
            return

        tokens = [t for t in self._query.split() if t]
        allow_dnd = not tokens and not self._active_group
        shown = 0
        for idx, st in enumerate(self._favorites):
            if self._active_group and st.group != self._active_group:
                continue
            if tokens and not all(tok in st.search_index for tok in tokens):
                continue
            shown += 1
            self._list_box.append(self._build_fav_row(idx, st, allow_dnd=allow_dnd))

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

    def _build_fav_row(self, idx: int, st: RadioStation, *, allow_dnd: bool) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        row.add_css_class("erm-row")
        if self._active_uuid == st.uuid:
            row.add_css_class("active")

        # Direct drag-and-drop reorder when unfiltered
        if allow_dnd:
            drag_src = Gtk.DragSource()
            drag_src.set_actions(Gdk.DragAction.MOVE)
            drag_src.connect(
                "prepare",
                lambda _src, _x, _y, i=idx: Gdk.ContentProvider.new_for_value(GObject.Value(int, i)),
            )
            row.add_controller(drag_src)

            drop_tgt = Gtk.DropTarget.new(int, Gdk.DragAction.MOVE)
            drop_tgt.connect("drop", self._on_row_drop, idx)
            row.add_controller(drop_tgt)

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

        meta_parts = [p for p in (st.group, st.location_label or st.quality_label) if p]
        if meta_parts:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(" · ".join(meta_parts))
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

    def _on_row_drop(self, _target: Gtk.DropTarget, value: int, _x: float, _y: float, to_idx: int) -> bool:
        if isinstance(value, int) and value != to_idx:
            GLib.idle_add(self._on_move, value, to_idx)
            return True
        return False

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

    def _build_song_row(self, entry: SongLogEntry) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("erm-row")

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)
        info.set_cursor_from_name("pointer")

        title_lbl = Gtk.Label(label="")
        title_lbl.set_text(entry.title)
        title_lbl.add_css_class("erm-station-name")
        title_lbl.set_xalign(0.0)
        title_lbl.set_hexpand(True)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_lbl.set_width_chars(6)
        title_lbl.set_tooltip_text(f"{entry.title}\n{_('Click to copy')}")
        info.append(title_lbl)

        ts_str = heard_time_label(entry.heard_at)
        meta = " · ".join(p for p in (ts_str, entry.station_name) if p)
        if meta:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(meta)
            meta_lbl.add_css_class("erm-station-meta")
            meta_lbl.set_xalign(0.0)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_lbl.set_width_chars(6)
            info.append(meta_lbl)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect(
            "released",
            lambda _g, _n, _x, _y, t=entry.title: self._on_copy_song(t) if self._on_copy_song else None,
        )
        info.add_controller(click)
        row.append(info)

        if self._on_lookup_song is not None:
            menu_btn = Gtk.MenuButton()
            menu_btn.set_icon_name("view-more-symbolic")
            menu_btn.add_css_class("erm-icon-btn")
            menu_btn.set_focus_on_click(False)
            menu_btn.set_valign(Gtk.Align.CENTER)
            menu_btn.set_tooltip_text(_("Find song"))
            menu_btn.set_popover(self._build_song_lookup_popover(entry.title))
            row.append(menu_btn)
        return row

    def _build_queue_row(self, idx: int, item: AudioContribution) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("erm-row")
        if self._active_contribution_id == item.id:
            row.add_css_class("active")

        click_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        click_area.set_hexpand(True)
        click_area.set_cursor_from_name("pointer")

        num = Gtk.Label(label=str(idx + 1))
        num.add_css_class("erm-slot-badge")
        num.set_valign(Gtk.Align.CENTER)
        click_area.append(num)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        title_lbl = Gtk.Label(label="")
        title_lbl.set_text(item.title)
        title_lbl.add_css_class("erm-station-name")
        title_lbl.set_xalign(0.0)
        title_lbl.set_hexpand(True)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_lbl.set_width_chars(6)
        title_lbl.set_tooltip_text(item.title)
        info.append(title_lbl)

        meta_parts = [p for p in (item.broadcaster, format_duration(item.duration_sec) if item.duration_sec > 0 else "") if p]
        if meta_parts:
            meta_lbl = Gtk.Label(label="")
            meta_lbl.set_text(" · ".join(meta_parts))
            meta_lbl.add_css_class("erm-station-meta")
            meta_lbl.set_xalign(0.0)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_lbl.set_width_chars(6)
            info.append(meta_lbl)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect(
            "released",
            lambda _g, _n, _x, _y, c=item: self._on_play_contribution(c) if self._on_play_contribution else None,
        )
        click_area.add_controller(click)
        click_area.append(info)
        row.append(click_area)

        if self._on_open_contribution_website is not None and is_safe_https_url(item.web_url):
            web_btn = Gtk.Button(label="↗")
            web_btn.add_css_class("erm-collapse-btn")
            web_btn.set_focus_on_click(False)
            web_btn.set_valign(Gtk.Align.CENTER)
            web_btn.set_tooltip_text(_("Open website"))
            web_btn.connect("clicked", lambda _b, u=item.web_url: self._on_open_contribution_website(u))
            row.append(web_btn)

        if self._on_remove_queue is not None:
            rem_btn = Gtk.Button(label="✕")
            rem_btn.add_css_class("erm-collapse-btn")
            rem_btn.set_focus_on_click(False)
            rem_btn.set_valign(Gtk.Align.CENTER)
            rem_btn.set_tooltip_text(_("Remove from queue"))
            rem_btn.connect("clicked", lambda _b, cid=item.id: self._on_remove_queue(cid))
            row.append(rem_btn)
        return row

    def _build_song_lookup_popover(self, title: str) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def add_btn(label: str, cb: Callable[[], None]) -> None:
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b: (pop.popdown(), cb()))
            box.append(btn)

        if self._on_copy_song is not None:
            add_btn(_("Copy song title"), lambda: self._on_copy_song(title))
        if self._on_lookup_song is not None:
            add_btn(_("Search MusicBrainz"), lambda: self._on_lookup_song("musicbrainz", title))
            add_btn(_("Search YouTube Music"), lambda: self._on_lookup_song("youtube_music", title))
            add_btn(_("Search Spotify"), lambda: self._on_lookup_song("spotify", title))
        pop.set_child(box)
        return pop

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

        # Inline mood collection / group assignment
        if self._on_set_group is not None:
            grp_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            grp_entry = Gtk.Entry()
            grp_entry.add_css_class("erm-search")
            grp_entry.set_placeholder_text(_("Group (e.g. Focus)…"))
            grp_entry.set_text(st.group)
            grp_entry.set_width_chars(14)
            guard_text_field(grp_entry, max_length=48)
            grp_btn = Gtk.Button(label=_("Set"))
            grp_btn.add_css_class("erm-btn")
            grp_btn.set_focus_on_click(False)

            def do_set_group(*_args) -> None:
                new_grp = grp_entry.get_text()
                pop.popdown()
                GLib.idle_add(self._on_set_group, st.uuid, new_grp)

            grp_entry.connect("activate", do_set_group)
            grp_btn.connect("clicked", do_set_group)
            grp_row.append(grp_entry)
            grp_row.append(grp_btn)
            box.append(grp_row)

        add_action(_("Remove"), lambda: self._on_remove(st.uuid))
        pop.set_child(box)
        return pop
