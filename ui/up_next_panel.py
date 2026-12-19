"""Dedicated Up Next playback queue panel for Audio Atlas."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.i18n import _
from radio.topic_search import AudioContribution, format_duration

MIN_WIDTH = 220


class UpNextPanel(Gtk.Box):
    """Resizable right-hand Up Next queue with Play, reorder (Up/Down), Remove, and Clear (with Undo)."""

    def __init__(
        self,
        *,
        on_play: Callable[[AudioContribution], None],
        on_move: Callable[[int, int], None],
        on_remove: Callable[[str], None],
        on_clear: Callable[[], None],
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("erm-drawer")
        self.add_css_class("erm-up-next")
        self.set_size_request(MIN_WIDTH, -1)

        self._on_play = on_play
        self._on_move = on_move
        self._on_remove = on_remove
        self._on_clear = on_clear
        self._items: list[AudioContribution] = []
        self._active_id: str | None = None
        self._is_playing: bool = False
        self._last_sig: tuple | None = None

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.set_margin_top(10)
        hdr.set_margin_start(12)
        hdr.set_margin_end(8)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_col.set_hexpand(True)

        title_lbl = Gtk.Label(label=_("Up Next"))
        title_lbl.add_css_class("erm-section-title")
        title_lbl.set_xalign(0.0)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_col.append(title_lbl)

        self._count_lbl = Gtk.Label(label=_("{0} in queue").format(0))
        self._count_lbl.add_css_class("erm-station-meta")
        self._count_lbl.set_xalign(0.0)
        self._count_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_col.append(self._count_lbl)
        hdr.append(title_col)

        self._play_btn = Gtk.Button(label=_("Play"))
        self._play_btn.add_css_class("erm-chip")
        self._play_btn.set_focus_on_click(False)
        self._play_btn.set_visible(False)
        self._play_btn.connect("clicked", self._on_play_first)
        hdr.append(self._play_btn)

        self._clear_btn = Gtk.Button(label=_("Clear"))
        self._clear_btn.add_css_class("erm-chip")
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.set_tooltip_text(_("Clear queue"))
        self._clear_btn.set_visible(False)
        self._clear_btn.connect("clicked", lambda _b: self._on_clear())
        hdr.append(self._clear_btn)

        if on_hide is not None:
            hide_btn = Gtk.Button(label="×")
            hide_btn.add_css_class("erm-collapse-btn")
            hide_btn.set_focus_on_click(False)
            hide_btn.set_tooltip_text(_("Close"))
            hide_btn.connect("clicked", lambda _b: on_hide())
            hdr.append(hide_btn)

        self.append(hdr)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.append(sep)

        # Empty state
        self._empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._empty_box.set_valign(Gtk.Align.CENTER)
        self._empty_box.set_vexpand(True)
        self._empty_box.set_margin_start(20)
        self._empty_box.set_margin_end(20)

        empty_title = Gtk.Label(label=_("Up Next is empty"))
        empty_title.add_css_class("erm-station-name")
        empty_title.set_wrap(True)
        empty_title.set_justify(Gtk.Justification.CENTER)
        self._empty_box.append(empty_title)

        empty_desc = Gtk.Label(
            label=_("Queue episodes from Topics. They play automatically in order.")
        )
        empty_desc.add_css_class("erm-station-meta")
        empty_desc.set_wrap(True)
        empty_desc.set_justify(Gtk.Justification.CENTER)
        self._empty_box.append(empty_desc)
        self.append(self._empty_box)

        # Scrollable list
        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_vexpand(True)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._list_box.set_margin_start(8)
        self._list_box.set_margin_end(8)
        self._list_box.set_margin_top(4)
        self._list_box.set_margin_bottom(8)
        self._scroll.set_child(self._list_box)
        self._scroll.set_visible(False)
        self.append(self._scroll)

    def _on_play_first(self, _btn: Gtk.Button) -> None:
        if self._items:
            self._on_play(self._items[0])

    def set_items(
        self,
        items: list[AudioContribution],
        *,
        active_id: str | None = None,
        is_playing: bool = False,
    ) -> None:
        sig = (
            tuple((c.id, c.title, c.broadcaster, c.show_title, c.duration_sec) for c in items),
            active_id,
            bool(is_playing),
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig
        self._items = list(items)
        self._active_id = active_id
        self._is_playing = bool(is_playing)
        self._rebuild()

    def _rebuild(self) -> None:
        child = self._list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list_box.remove(child)
            child = nxt

        n = len(self._items)
        total_sec = sum(max(0, int(it.duration_sec or 0)) for it in self._items)
        if total_sec > 0:
            self._count_lbl.set_text(
                f"{_('{0} in queue').format(n)} · {format_duration(total_sec)}"
            )
        else:
            self._count_lbl.set_text(_("{0} in queue").format(n))

        playing_from_queue = self._is_playing and any(
            it.id == self._active_id for it in self._items
        )
        self._play_btn.set_visible(n > 0 and not playing_from_queue)
        self._clear_btn.set_visible(n > 0)
        self._empty_box.set_visible(n == 0)
        self._scroll.set_visible(n > 0)

        for idx, item in enumerate(self._items):
            row = self._build_row(idx, item, n)
            self._list_box.append(row)

    def _build_row(self, idx: int, item: AudioContribution, total: int) -> Gtk.Widget:
        active = self._is_playing and item.id == self._active_id
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        card.add_css_class("erm-station-row")
        if active:
            card.add_css_class("active")

        play_btn = Gtk.Button()
        play_btn.add_css_class("erm-row-play-btn")
        play_btn.set_hexpand(True)
        play_btn.set_focus_on_click(False)
        play_btn.connect("clicked", lambda _b, it=item: self._on_play(it))

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(label=item.title)
        title.set_use_markup(False)
        title.add_css_class("erm-station-name")
        title.set_xalign(0.0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        info.append(title)

        meta_parts = [p for p in (item.broadcaster, item.show_title) if p]
        if item.duration_sec and item.duration_sec > 0:
            meta_parts.append(format_duration(item.duration_sec))
        if meta_parts:
            meta = Gtk.Label(label=" · ".join(meta_parts))
            meta.set_use_markup(False)
            meta.add_css_class("erm-station-meta")
            meta.set_xalign(0.0)
            meta.set_ellipsize(Pango.EllipsizeMode.END)
            info.append(meta)

        play_btn.set_child(info)
        card.append(play_btn)

        # Reorder controls (accessible, keyboard & mouse friendly)
        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1)
        btns.set_valign(Gtk.Align.CENTER)

        up_btn = Gtk.Button(label="↑")
        up_btn.add_css_class("erm-mini-icon-btn")
        up_btn.set_focus_on_click(False)
        up_btn.set_sensitive(idx > 0)
        up_btn.set_tooltip_text(_("Move up"))
        up_btn.connect("clicked", lambda _b, i=idx: self._on_move(i, i - 1))
        btns.append(up_btn)

        dn_btn = Gtk.Button(label="↓")
        dn_btn.add_css_class("erm-mini-icon-btn")
        dn_btn.set_focus_on_click(False)
        dn_btn.set_sensitive(idx + 1 < total)
        dn_btn.set_tooltip_text(_("Move down"))
        dn_btn.connect("clicked", lambda _b, i=idx: self._on_move(i, i + 1))
        btns.append(dn_btn)

        rm_btn = Gtk.Button(label="×")
        rm_btn.add_css_class("erm-mini-icon-btn")
        rm_btn.set_focus_on_click(False)
        rm_btn.set_tooltip_text(_("Remove"))
        rm_btn.connect("clicked", lambda _b, iid=item.id: self._on_remove(iid))
        btns.append(rm_btn)

        card.append(btns)
        return card
