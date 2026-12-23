"""GTK 4 Playlists panel & Add-to-Playlist dialog (mixed podcasts + streaming items)."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.i18n import _
from radio.playlists import AudioPlaylist, AudioPlaylistEntry, AudioPlaylistStore
from radio.podcasts import podcast_progress_key
from radio.streaming import StreamingItem
from radio.topic_search import AudioContribution, format_duration

from .input_guard import guard_text_field


def _clear_box(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _provider_label(provider: str) -> str:
    return {
        "spotify": "Spotify",
        "apple_music": "Apple Music",
        "amazon_music": "Amazon Music",
        "mpris": "MPRIS",
    }.get(provider, provider.title())


def _kind_label(kind: str) -> str:
    return {
        "track": _("Track"),
        "playlist": _("Playlist"),
        "album": _("Album"),
        "show": _("Show"),
        "episode": _("Episode"),
    }.get(kind, _("Link"))


def _present_dialog(dlg: Gtk.Window, parent: Gtk.Window | None) -> Gtk.Window:
    """Present dlg above a layer-shell overlay parent (hiding overlay until dlg closes)."""
    if parent is not None and parent.has_css_class("erm-overlay-window"):
        if parent.get_visible():
            parent.set_visible(False)

            def _restore(*_args) -> None:
                if parent.get_application() is not None:
                    parent.set_visible(True)
                    parent.present()

            dlg.connect("destroy", _restore)
    elif parent is not None:
        dlg.set_transient_for(parent)
    dlg.present()
    return dlg


def show_add_to_playlist_dialog(
    parent: Gtk.Window | None,
    store: AudioPlaylistStore,
    *,
    contribution: AudioContribution | None = None,
    streaming_item: StreamingItem | None = None,
    on_changed: Callable[[], None] | None = None,
    on_toast: Callable[[str], None] | None = None,
) -> Gtk.Window | None:
    """Modal dialog to add a podcast episode or streaming item to a playlist."""
    if contribution is None and streaming_item is None:
        return None
    dedupe_key = (
        f"podcast:{podcast_progress_key(contribution)}"
        if contribution is not None
        else f"streaming:{streaming_item.provider}:{streaming_item.kind}:{streaming_item.id}"  # type: ignore[union-attr]
    )
    item_title = contribution.title if contribution is not None else streaming_item.title  # type: ignore[union-attr]

    dialog = Gtk.Window(title=_("Add to playlist"), modal=True)
    dialog.set_default_size(380, 360)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    root.set_margin_top(14)
    root.set_margin_bottom(14)
    root.set_margin_start(14)
    root.set_margin_end(14)
    dialog.set_child(root)

    sub = Gtk.Label(label=item_title)
    sub.add_css_class("erm-station-meta")
    sub.set_xalign(0.0)
    sub.set_ellipsize(Pango.EllipsizeMode.END)
    root.append(sub)

    def _add_to(pl: AudioPlaylist) -> None:
        if contribution is not None:
            ok = store.add_podcast_episode(pl.id, contribution)
        else:
            ok = store.add_streaming_item(pl.id, streaming_item)  # type: ignore[arg-type]
        if on_changed is not None:
            on_changed()
        if on_toast is not None:
            msg = _('Added to "{0}"').format(pl.name) if ok else _('Already in "{0}"').format(pl.name)
            on_toast(msg)
        dialog.close()

    create_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    name_entry = Gtk.Entry()
    name_entry.set_placeholder_text(_("New playlist name"))
    name_entry.set_hexpand(True)
    guard_text_field(name_entry, max_length=80)
    create_row.append(name_entry)

    def _create_and_add(*_args) -> None:
        name = name_entry.get_text().strip()
        if not name:
            return
        pl = store.create_playlist(name)
        if pl is not None:
            _add_to(pl)

    name_entry.connect("activate", _create_and_add)
    create_btn = Gtk.Button(label=_("Create"))
    create_btn.add_css_class("erm-btn")
    create_btn.add_css_class("accent")
    create_btn.connect("clicked", _create_and_add)
    create_row.append(create_btn)
    root.append(create_row)

    scroll = Gtk.ScrolledWindow()
    scroll.set_vexpand(True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    scroll.set_child(list_box)
    root.append(scroll)

    for pl in store.playlists:
        exists = any(e.dedupe_key == dedupe_key for e in pl.items)
        row_btn = Gtk.Button()
        row_btn.add_css_class("erm-btn")
        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon_lbl = Gtk.Label(label="✓" if exists else "+")
        row_box.append(icon_lbl)
        name_lbl = Gtk.Label(label=pl.name)
        name_lbl.set_xalign(0.0)
        name_lbl.set_hexpand(True)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        row_box.append(name_lbl)
        cnt_lbl = Gtk.Label(label=_("{0} items").format(len(pl.items)))
        cnt_lbl.add_css_class("erm-station-meta")
        row_box.append(cnt_lbl)
        row_btn.set_child(row_box)
        row_btn.connect("clicked", lambda _b, p=pl: _add_to(p))
        list_box.append(row_btn)

    close_btn = Gtk.Button(label=_("Cancel"))
    close_btn.add_css_class("erm-btn")
    close_btn.set_halign(Gtk.Align.END)
    close_btn.connect("clicked", lambda _b: dialog.close())
    root.append(close_btn)

    return _present_dialog(dialog, parent)


def _prompt_name_dialog(
    parent: Gtk.Window | None,
    *,
    title: str,
    initial: str,
    confirm_label: str,
    on_submit: Callable[[str], None],
) -> None:
    dlg = Gtk.Window(title=title, modal=True)
    dlg.set_default_size(340, 140)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(14)
    box.set_margin_bottom(14)
    box.set_margin_start(14)
    box.set_margin_end(14)
    dlg.set_child(box)

    entry = Gtk.Entry()
    entry.set_text(initial)
    entry.set_placeholder_text(_("Playlist name"))
    guard_text_field(entry, max_length=80)
    box.append(entry)

    btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    btns.set_halign(Gtk.Align.END)
    cancel_btn = Gtk.Button(label=_("Cancel"))
    cancel_btn.add_css_class("erm-btn")
    cancel_btn.connect("clicked", lambda _b: dlg.close())
    btns.append(cancel_btn)

    def _ok(*_args) -> None:
        val = entry.get_text().strip()
        if val:
            on_submit(val)
            dlg.close()

    entry.connect("activate", _ok)
    ok_btn = Gtk.Button(label=confirm_label)
    ok_btn.add_css_class("erm-btn")
    ok_btn.add_css_class("accent")
    ok_btn.connect("clicked", _ok)
    btns.append(ok_btn)
    box.append(btns)
    _present_dialog(dlg, parent)


def _confirm_dialog(
    parent: Gtk.Window | None,
    *,
    title: str,
    body: str,
    confirm_label: str,
    on_confirm: Callable[[], None],
) -> None:
    dlg = Gtk.Window()
    dlg.set_title(title)
    dlg.set_default_size(380, -1)
    dlg.set_modal(True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_margin_top(14)
    box.set_margin_bottom(14)
    box.set_margin_start(16)
    box.set_margin_end(16)
    lbl = Gtk.Label(label="")
    lbl.set_use_markup(False)
    lbl.set_text(body)
    lbl.set_wrap(True)
    lbl.set_xalign(0.0)
    box.append(lbl)
    btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btns.set_halign(Gtk.Align.END)
    cancel_btn = Gtk.Button(label=_("Cancel"))
    cancel_btn.connect("clicked", lambda _b: dlg.close())
    ok_btn = Gtk.Button(label=confirm_label)
    ok_btn.add_css_class("erm-btn")
    ok_btn.add_css_class("accent")

    def _go(_b: Gtk.Button) -> None:
        dlg.close()
        on_confirm()

    ok_btn.connect("clicked", _go)
    btns.append(cancel_btn)
    btns.append(ok_btn)
    box.append(btns)
    dlg.set_child(box)
    _present_dialog(dlg, parent)


def _pick_playlist_dialog(
    parent: Gtk.Window | None,
    playlists: list[AudioPlaylist],
    *,
    title: str,
    on_pick: Callable[[AudioPlaylist], None],
) -> None:
    dlg = Gtk.Window()
    dlg.set_title(title)
    dlg.set_default_size(360, 260)
    dlg.set_modal(True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_margin_top(14)
    box.set_margin_bottom(14)
    box.set_margin_start(16)
    box.set_margin_end(16)
    scroll = Gtk.ScrolledWindow()
    scroll.set_vexpand(True)
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    for pl in playlists:
        b = Gtk.Button()
        lbl = Gtk.Label(label="")
        lbl.set_use_markup(False)
        lbl.set_text(f"{pl.name} ({len(pl.items)})")
        lbl.set_xalign(0.0)
        b.set_child(lbl)

        def _choose(_b: Gtk.Button, chosen: AudioPlaylist = pl) -> None:
            dlg.close()
            on_pick(chosen)

        b.connect("clicked", _choose)
        rows.append(b)
    scroll.set_child(rows)
    box.append(scroll)
    cancel_btn = Gtk.Button(label=_("Cancel"))
    cancel_btn.set_halign(Gtk.Align.END)
    cancel_btn.connect("clicked", lambda _b: dlg.close())
    box.append(cancel_btn)
    dlg.set_child(box)
    _present_dialog(dlg, parent)


class PlaylistsPanel(Gtk.Box):
    """Browse, create, reorder, and play mixed playlists in the sidebar."""

    def __init__(
        self,
        *,
        store: AudioPlaylistStore,
        on_play_playlist: Callable[[str], None],
        on_play_entry: Callable[[str, str], None],
        on_play_prev: Callable[[], None],
        on_play_next: Callable[[], None],
        on_send_spotify_queue: Callable[[str], None] | None = None,
        is_spotify_connected: Callable[[], bool] | None = None,
        on_changed: Callable[[], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
        on_ask_ai: Callable[[], None] | None = None,
        on_open_builder: Callable[[str | None], None] | None = None,
        on_undo: Callable[[], None] | None = None,
        has_undo: Callable[[], bool] | None = None,
        on_record_undo: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_vexpand(True)
        self.set_hexpand(True)

        self._store = store
        self._on_play_playlist = on_play_playlist
        self._on_play_entry = on_play_entry
        self._on_play_prev = on_play_prev
        self._on_play_next = on_play_next
        self._on_send_spotify_queue = on_send_spotify_queue
        self._is_spotify_connected = is_spotify_connected or (lambda: False)
        self._on_changed = on_changed
        self._on_toast = on_toast
        self._on_ask_ai = on_ask_ai
        self._on_open_builder = on_open_builder
        self._on_undo = on_undo
        self._has_undo = has_undo or (lambda: False)
        self._on_record_undo = on_record_undo
        self._last_undo_token: Any = None

        self._playlists: list[AudioPlaylist] = []
        self._active_pl_id: str | None = None
        self._active_entry_id: str | None = None
        self._selected_pl_id: str | None = None
        self._select_mode: bool = False
        self._checked_ids: set[str] = set()

        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._content.set_vexpand(True)
        self.append(self._content)
        self._rebuild()

    def set_playlists(
        self,
        playlists: list[AudioPlaylist],
        active_playlist_id: str | None = None,
        active_entry_id: str | None = None,
    ) -> None:
        self._playlists = list(playlists)
        self._active_pl_id = active_playlist_id
        self._active_entry_id = active_entry_id
        if self._selected_pl_id and not any(p.id == self._selected_pl_id for p in self._playlists):
            self._selected_pl_id = None
        self._rebuild()

    def _notify_changed(self) -> None:
        self._playlists = self._store.playlists
        if self._on_changed is not None:
            self._on_changed()
        else:
            self._rebuild()

    def _parent_window(self) -> Gtk.Window | None:
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def _record_undo(self, token: Any) -> None:
        if token is None:
            return
        if self._on_record_undo is not None:
            self._on_record_undo(token)
        else:
            self._last_undo_token = token

    def _create_playlist(self) -> None:
        def _submit(name: str) -> None:
            res = self._store.create_with_entries(name, ())
            if res.ok and res.playlist_id:
                self._record_undo(res.undo_token)
                self._selected_pl_id = res.playlist_id
                self._notify_changed()

        _prompt_name_dialog(
            self._parent_window(),
            title=_("New playlist"),
            initial="",
            confirm_label=_("Create"),
            on_submit=_submit,
        )

    def _rename_playlist(self, pl: AudioPlaylist) -> None:
        def _submit(name: str) -> None:
            res = self._store.rename_playlist_checked(pl.id, name)
            if res.ok:
                self._record_undo(res.undo_token)
                self._notify_changed()

        _prompt_name_dialog(
            self._parent_window(),
            title=_("Rename playlist"),
            initial=pl.name,
            confirm_label=_("Save"),
            on_submit=_submit,
        )

    def _duplicate_playlist(self, pl: AudioPlaylist) -> None:
        def _submit(name: str) -> None:
            res = self._store.duplicate_playlist(pl.id, name)
            if res.ok and res.playlist_id:
                self._record_undo(res.undo_token)
                self._selected_pl_id = res.playlist_id
                if self._on_toast is not None:
                    self._on_toast(_('Duplicated "{0}" as "{1}"').format(pl.name, name))
                self._notify_changed()

        _prompt_name_dialog(
            self._parent_window(),
            title=_("Duplicate playlist"),
            initial=f"{pl.name} (Copy)",
            confirm_label=_("Duplicate"),
            on_submit=_submit,
        )

    def _delete_playlist(self, pl: AudioPlaylist) -> None:
        def _confirm() -> None:
            res = self._store.delete_playlist_checked(pl.id, expected_revision=pl.revision)
            if res.ok:
                self._record_undo(res.undo_token)
                if self._selected_pl_id == pl.id:
                    self._selected_pl_id = None
                    self._select_mode = False
                    self._checked_ids.clear()
                if self._on_toast is not None:
                    self._on_toast(_('Deleted "{0}"').format(pl.name))
                self._notify_changed()
            elif self._on_toast is not None and res.message:
                self._on_toast(res.message)

        _confirm_dialog(
            self._parent_window(),
            title=_("Delete playlist"),
            body=_('Delete "{0}" ({1} items)?').format(pl.name, len(pl.items)),
            confirm_label=_("Delete"),
            on_confirm=_confirm,
        )

    def _clear_playlist(self, pl: AudioPlaylist) -> None:
        if not pl.items:
            return

        def _confirm() -> None:
            res = self._store.clear_playlist(pl.id, expected_revision=pl.revision)
            if res.ok:
                self._record_undo(res.undo_token)
                self._select_mode = False
                self._checked_ids.clear()
                if self._on_toast is not None:
                    self._on_toast(_('Cleared "{0}"').format(pl.name))
                self._notify_changed()
            elif self._on_toast is not None and res.message:
                self._on_toast(res.message)

        _confirm_dialog(
            self._parent_window(),
            title=_("Clear playlist"),
            body=_('Remove all {0} items from "{1}"?').format(len(pl.items), pl.name),
            confirm_label=_("Clear"),
            on_confirm=_confirm,
        )

    def _remove_selected_entries(self, pl: AudioPlaylist) -> None:
        targets = [e for e in pl.items if e.id in self._checked_ids]
        if not targets:
            return
        preview = "\n".join(f"• {e.title}" for e in targets[:8])
        if len(targets) > 8:
            preview += f"\n… (+{len(targets) - 8})"

        def _confirm() -> None:
            res = self._store.remove_entries_by_ids(
                pl.id, {e.id for e in targets}, expected_revision=pl.revision
            )
            if res.ok:
                self._record_undo(res.undo_token)
                self._select_mode = False
                self._checked_ids.clear()
                if self._on_toast is not None:
                    self._on_toast(_('Removed {0} items from "{1}"').format(res.affected_count, pl.name))
                self._notify_changed()
            elif self._on_toast is not None and res.message:
                self._on_toast(res.message)

        _confirm_dialog(
            self._parent_window(),
            title=_("Remove selected items"),
            body=f"{_('Remove {0} items from \"{1}\"?').format(len(targets), pl.name)}\n\n{preview}",
            confirm_label=_("Remove"),
            on_confirm=_confirm,
        )

    def _undo_last(self) -> None:
        if self._on_undo is not None and self._has_undo():
            self._on_undo()
            return
        if self._last_undo_token is not None:
            res = self._store.undo(self._last_undo_token)
            if res.ok:
                self._last_undo_token = None
                if self._on_toast is not None:
                    self._on_toast(_("Undone."))
                self._notify_changed()
            elif self._on_toast is not None:
                self._on_toast(res.message)

    def _rebuild(self) -> None:
        _clear_box(self._content)
        selected = (
            next((p for p in self._playlists if p.id == self._selected_pl_id), None)
            if self._selected_pl_id
            else None
        )
        if selected is not None:
            self._build_detail(selected)
        else:
            self._build_list()

    def _build_list(self) -> None:
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.set_margin_start(10)
        hdr.set_margin_end(8)
        cnt = Gtk.Label(label=_("{0} playlists").format(len(self._playlists)))
        cnt.add_css_class("erm-station-meta")
        cnt.set_xalign(0.0)
        cnt.set_hexpand(True)
        hdr.append(cnt)

        if self._last_undo_token is not None or self._has_undo():
            undo_btn = Gtk.Button(label=f"↶ {_('Undo')}")
            undo_btn.add_css_class("erm-btn")
            undo_btn.set_focus_on_click(False)
            undo_btn.connect("clicked", lambda _b: self._undo_last())
            hdr.append(undo_btn)

        if self._on_ask_ai is not None:
            ai_btn = Gtk.Button(label=f"✨ {_('Ask AI')}")
            ai_btn.add_css_class("erm-btn")
            ai_btn.set_focus_on_click(False)
            ai_btn.connect("clicked", lambda _b: self._on_ask_ai())  # type: ignore[misc]
            hdr.append(ai_btn)

        new_btn = Gtk.Button(label=f"+ {_('New')}")
        new_btn.add_css_class("erm-btn")
        new_btn.set_focus_on_click(False)
        new_btn.connect("clicked", lambda _b: self._create_playlist())
        hdr.append(new_btn)
        self._content.append(hdr)

        if not self._playlists:
            empty = Gtk.Label(
                label=_("Create a playlist to mix podcast episodes with Spotify, Apple Music, and Amazon Music.")
            )
            empty.add_css_class("erm-station-meta")
            empty.set_wrap(True)
            empty.set_justify(Gtk.Justification.CENTER)
            empty.set_margin_top(20)
            empty.set_margin_start(12)
            empty.set_margin_end(12)
            self._content.append(empty)
            return

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        rows.set_margin_start(8)
        rows.set_margin_end(8)
        scroll.set_child(rows)

        for pl in self._playlists:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            row.add_css_class("erm-fav-row")
            if self._active_pl_id == pl.id:
                row.add_css_class("active")

            open_btn = Gtk.Button()
            open_btn.add_css_class("erm-btn")
            open_btn.set_hexpand(True)
            open_btn.set_focus_on_click(False)
            meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            lbl = Gtk.Label(label=pl.name)
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(lbl)
            sub = Gtk.Label(label=_("{0} items").format(len(pl.items)))
            sub.add_css_class("erm-station-meta")
            sub.set_xalign(0.0)
            meta.append(sub)
            open_btn.set_child(meta)
            open_btn.connect("clicked", lambda _b, pid=pl.id: self._select_playlist(pid))
            row.append(open_btn)

            play_btn = Gtk.Button(label="▶")
            play_btn.add_css_class("erm-btn")
            play_btn.set_focus_on_click(False)
            play_btn.set_sensitive(bool(pl.items))
            play_btn.set_tooltip_text(_("Play"))
            play_btn.connect("clicked", lambda _b, pid=pl.id: self._on_play_playlist(pid))
            row.append(play_btn)

            del_btn = Gtk.Button(label="×")
            del_btn.add_css_class("erm-collapse-btn")
            del_btn.set_focus_on_click(False)
            del_btn.set_tooltip_text(_("Delete"))
            del_btn.connect("clicked", lambda _b, p=pl: self._delete_playlist(p))
            row.append(del_btn)
            rows.append(row)

        self._content.append(scroll)

    def _select_playlist(self, playlist_id: str | None) -> None:
        self._selected_pl_id = playlist_id
        self._select_mode = False
        self._checked_ids.clear()
        self._rebuild()

    def _build_detail(self, pl: AudioPlaylist) -> None:
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        hdr.set_margin_start(6)
        hdr.set_margin_end(8)
        back_btn = Gtk.Button(label="‹")
        back_btn.add_css_class("erm-collapse-btn")
        back_btn.set_focus_on_click(False)
        back_btn.set_tooltip_text(_("Back"))
        back_btn.connect("clicked", lambda _b: self._select_playlist(None))
        hdr.append(back_btn)

        title = Gtk.Label(label="")
        title.set_use_markup(False)
        title.set_text(pl.name)
        title.add_css_class("erm-station-name")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        hdr.append(title)

        if self._last_undo_token is not None or self._has_undo():
            undo_btn = Gtk.Button(label="↶")
            undo_btn.add_css_class("erm-collapse-btn")
            undo_btn.set_focus_on_click(False)
            undo_btn.set_tooltip_text(_("Undo"))
            undo_btn.connect("clicked", lambda _b: self._undo_last())
            hdr.append(undo_btn)

        more_btn = Gtk.MenuButton(label="⋯")
        more_btn.add_css_class("erm-collapse-btn")
        more_btn.set_focus_on_click(False)
        more_pop = Gtk.Popover()
        more_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for lbl_txt, cb, enabled in (
            (_("Rename"), lambda: self._rename_playlist(pl), True),
            (_("Duplicate"), lambda: self._duplicate_playlist(pl), True),
            (_("Clear playlist"), lambda: self._clear_playlist(pl), bool(pl.items)),
            (_("Delete"), lambda: self._delete_playlist(pl), True),
        ):
            mb = Gtk.Button(label=lbl_txt)
            mb.add_css_class("erm-btn")
            mb.set_sensitive(enabled)
            mb.connect("clicked", lambda _b, fn=cb: (more_pop.popdown(), fn()))
            more_box.append(mb)
        more_pop.set_child(more_box)
        more_btn.set_popover(more_pop)
        hdr.append(more_btn)
        self._content.append(hdr)

        actions = Gtk.FlowBox()
        actions.set_selection_mode(Gtk.SelectionMode.NONE)
        actions.set_row_spacing(4)
        actions.set_column_spacing(4)
        actions.set_margin_start(8)
        actions.set_margin_end(8)
        play_btn = Gtk.Button(label=f"▶ {_('Play')}")
        play_btn.add_css_class("erm-btn")
        play_btn.add_css_class("accent")
        play_btn.set_focus_on_click(False)
        play_btn.set_sensitive(bool(pl.items))
        play_btn.connect("clicked", lambda _b: self._on_play_playlist(pl.id))
        actions.append(play_btn)

        if self._on_open_builder is not None:
            add_btn = Gtk.Button(label=f"+ {_('Add music')}")
            add_btn.add_css_class("erm-btn")
            add_btn.set_focus_on_click(False)
            add_btn.connect("clicked", lambda _b: self._on_open_builder(pl.id))  # type: ignore[misc]
            actions.append(add_btn)

        if len(pl.items) >= 2:
            sort_btn = Gtk.MenuButton(label=f"⇅ {_('Sort')}")
            sort_btn.add_css_class("erm-btn")
            sort_btn.set_focus_on_click(False)
            spop = Gtk.Popover()
            sbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            for order_key, order_lbl in (
                ("podcasts_first", _("Podcasts first")),
                ("streaming_first", _("Music first")),
                ("shortest_first", _("Shortest first")),
                ("longest_first", _("Longest first")),
                ("title_asc", _("Title A–Z")),
                ("artist_asc", _("Artist A–Z")),
            ):
                sb = Gtk.Button(label=order_lbl)
                sb.add_css_class("erm-btn")

                def _do_sort(_b: Gtk.Button, ok_key: str = order_key) -> None:
                    spop.popdown()
                    res = self._store.sort_entries_checked(pl.id, ok_key)
                    if res.ok and res.error_code != "unchanged":
                        self._record_undo(res.undo_token)
                        if self._on_toast is not None:
                            self._on_toast(_('Sorted "{0}"').format(pl.name))
                        self._notify_changed()

                sb.connect("clicked", _do_sort)
                sbox.append(sb)
            spop.set_child(sbox)
            sort_btn.set_popover(spop)
            actions.append(sort_btn)

        if pl.items:
            sel_btn = Gtk.ToggleButton(label=_("Select"))
            sel_btn.set_active(self._select_mode)
            sel_btn.set_focus_on_click(False)

            def _toggle_sel(b: Gtk.ToggleButton) -> None:
                self._select_mode = b.get_active()
                if not self._select_mode:
                    self._checked_ids.clear()
                self._rebuild()

            sel_btn.connect("toggled", _toggle_sel)
            actions.append(sel_btn)

        if self._active_pl_id == pl.id:
            prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
            prev_btn.add_css_class("erm-btn")
            prev_btn.set_focus_on_click(False)
            prev_btn.connect("clicked", lambda _b: self._on_play_prev())
            actions.append(prev_btn)

            next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
            next_btn.add_css_class("erm-btn")
            next_btn.set_focus_on_click(False)
            next_btn.connect("clicked", lambda _b: self._on_play_next())
            actions.append(next_btn)

        has_sp = (
            self._on_send_spotify_queue is not None
            and self._is_spotify_connected()
            and any(
                e.kind == "streaming"
                and e.streaming is not None
                and e.streaming.provider == "spotify"
                and (e.streaming.uri.startswith("spotify:track:") or e.streaming.uri.startswith("spotify:episode:"))
                for e in pl.items
            )
        )
        if has_sp:
            q_btn = Gtk.Button(label=_("Queue on Spotify"))
            q_btn.add_css_class("erm-btn")
            q_btn.set_focus_on_click(False)
            q_btn.connect("clicked", lambda _b: self._on_send_spotify_queue(pl.id))  # type: ignore[misc]
            actions.append(q_btn)
        self._content.append(actions)

        if any(e.kind == "streaming" for e in pl.items):
            hint_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hint_row.set_margin_start(8)
            hint_row.set_margin_end(8)
            hint_lbl = Gtk.Label(
                label=_("Music titles play via your signed-in browser or player app (Cider / Spotify).")
            )
            hint_lbl.set_use_markup(False)
            hint_lbl.set_wrap(True)
            hint_lbl.set_xalign(0.0)
            hint_lbl.set_hexpand(True)
            hint_lbl.add_css_class("erm-station-meta")
            hint_row.append(hint_lbl)

            def _open_pl_guide(_b: Gtk.Button) -> None:
                from .streaming_view import show_remote_playback_guide_dialog

                root = self.get_root()
                show_remote_playback_guide_dialog(root if isinstance(root, Gtk.Window) else None)

            pl_guide_btn = Gtk.Button(label=_("How to play"))
            pl_guide_btn.add_css_class("erm-btn")
            pl_guide_btn.set_focus_on_click(False)
            pl_guide_btn.set_valign(Gtk.Align.CENTER)
            pl_guide_btn.connect("clicked", _open_pl_guide)
            hint_row.append(pl_guide_btn)
            self._content.append(hint_row)

        if self._select_mode:
            sbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            sbar.set_margin_start(8)
            sbar.set_margin_end(8)
            sl_lbl = Gtk.Label(label=_("{0} selected").format(len(self._checked_ids)))
            sl_lbl.add_css_class("erm-station-meta")
            sbar.append(sl_lbl)
            all_b = Gtk.Button(label=_("Select all"))
            all_b.add_css_class("erm-btn")
            all_b.connect("clicked", lambda _b: (self._checked_ids.update(e.id for e in pl.items), self._rebuild()))
            sbar.append(all_b)
            clr_b = Gtk.Button(label=_("Clear selection"))
            clr_b.add_css_class("erm-btn")
            clr_b.connect("clicked", lambda _b: (self._checked_ids.clear(), self._rebuild()))
            sbar.append(clr_b)
            rm_sel_b = Gtk.Button(label=_("Remove selected"))
            rm_sel_b.add_css_class("erm-btn")
            rm_sel_b.set_sensitive(bool(self._checked_ids))
            rm_sel_b.connect("clicked", lambda _b: self._remove_selected_entries(pl))
            sbar.append(rm_sel_b)
            self._content.append(sbar)

        if not pl.items:
            empty = Gtk.Label(
                label=_("No items yet. Use the + Playlist button on any podcast episode or music item.")
            )
            empty.add_css_class("erm-station-meta")
            empty.set_wrap(True)
            empty.set_margin_top(18)
            empty.set_margin_start(12)
            empty.set_margin_end(12)
            self._content.append(empty)
            return

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        rows.set_margin_start(8)
        rows.set_margin_end(8)
        scroll.set_child(rows)

        for idx, entry in enumerate(pl.items):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            row.add_css_class("erm-fav-row")
            if self._active_pl_id == pl.id and self._active_entry_id == entry.id:
                row.add_css_class("active")

            if self._select_mode:
                chk = Gtk.CheckButton()
                chk.set_active(entry.id in self._checked_ids)

                def _on_chk(b: Gtk.CheckButton, eid: str = entry.id) -> None:
                    if b.get_active():
                        self._checked_ids.add(eid)
                    else:
                        self._checked_ids.discard(eid)
                    self._rebuild()

                chk.connect("toggled", _on_chk)
                row.append(chk)

            meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            meta.set_hexpand(True)
            tl = Gtk.Label(label="")
            tl.set_use_markup(False)
            tl.set_text(entry.title)
            tl.set_xalign(0.0)
            tl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(tl)

            badge = (
                _("Podcast")
                if entry.kind == "podcast_episode"
                else f"{_provider_label(entry.streaming.provider)} · {_kind_label(entry.streaming.kind)}"  # type: ignore[union-attr]
            )
            parts = [badge]
            if entry.subtitle:
                parts.append(entry.subtitle)
            if entry.duration_sec > 0:
                parts.append(format_duration(entry.duration_sec))
            sl = Gtk.Label(label="")
            sl.set_use_markup(False)
            sl.set_text(" · ".join(parts))
            sl.add_css_class("erm-station-meta")
            sl.set_xalign(0.0)
            sl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(sl)
            row.append(meta)

            if not self._select_mode:
                if idx > 0:
                    up_btn = Gtk.Button(label="↑")
                    up_btn.add_css_class("erm-collapse-btn")
                    up_btn.set_focus_on_click(False)
                    up_btn.connect("clicked", lambda _b, i=idx: self._move(pl.id, i, i - 1))
                    row.append(up_btn)
                if idx + 1 < len(pl.items):
                    dn_btn = Gtk.Button(label="↓")
                    dn_btn.add_css_class("erm-collapse-btn")
                    dn_btn.set_focus_on_click(False)
                    dn_btn.connect("clicked", lambda _b, i=idx: self._move(pl.id, i, i + 1))
                    row.append(dn_btn)

                play_e_btn = Gtk.Button(label="▶")
                play_e_btn.add_css_class("erm-btn")
                play_e_btn.set_focus_on_click(False)
                play_e_btn.set_tooltip_text(_("Play"))
                play_e_btn.connect("clicked", lambda _b, eid=entry.id: self._on_play_entry(pl.id, eid))
                row.append(play_e_btn)

                rm_btn = Gtk.Button(label="×")
                rm_btn.add_css_class("erm-collapse-btn")
                rm_btn.set_focus_on_click(False)
                rm_btn.set_tooltip_text(_("Remove"))
                rm_btn.connect("clicked", lambda _b, e=entry: self._remove_entry(pl.id, e))
                row.append(rm_btn)
            rows.append(row)

        self._content.append(scroll)

    def _move(self, playlist_id: str, old_idx: int, new_idx: int) -> None:
        res = self._store.move_entry_checked(playlist_id, old_idx, new_idx)
        if res.ok:
            self._record_undo(res.undo_token)
            self._notify_changed()

    def _remove_entry(self, playlist_id: str, entry: AudioPlaylistEntry) -> None:
        res = self._store.remove_entries_by_ids(playlist_id, {entry.id})
        if res.ok:
            self._record_undo(res.undo_token)
            if self._on_toast is not None:
                self._on_toast(_('Removed "{0}"').format(entry.title))
            self._notify_changed()
