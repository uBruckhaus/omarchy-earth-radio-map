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


def show_add_to_playlist_dialog(
    parent: Gtk.Window | None,
    store: AudioPlaylistStore,
    *,
    contribution: AudioContribution | None = None,
    streaming_item: StreamingItem | None = None,
    on_changed: Callable[[], None] | None = None,
    on_toast: Callable[[str], None] | None = None,
) -> None:
    """Modal dialog to add a podcast episode or streaming item to a playlist."""
    if contribution is None and streaming_item is None:
        return
    dedupe_key = (
        f"podcast:{podcast_progress_key(contribution)}"
        if contribution is not None
        else f"streaming:{streaming_item.provider}:{streaming_item.kind}:{streaming_item.id}"  # type: ignore[union-attr]
    )
    item_title = contribution.title if contribution is not None else streaming_item.title  # type: ignore[union-attr]

    dialog = Gtk.Window(title=_("Add to playlist"), modal=True)
    if parent is not None:
        dialog.set_transient_for(parent)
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

    dialog.present()


def _prompt_name_dialog(
    parent: Gtk.Window | None,
    *,
    title: str,
    initial: str,
    confirm_label: str,
    on_submit: Callable[[str], None],
) -> None:
    dlg = Gtk.Window(title=title, modal=True)
    if parent is not None:
        dlg.set_transient_for(parent)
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
    dlg.present()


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

        self._playlists: list[AudioPlaylist] = []
        self._active_pl_id: str | None = None
        self._active_entry_id: str | None = None
        self._selected_pl_id: str | None = None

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

    def _create_playlist(self) -> None:
        def _submit(name: str) -> None:
            pl = self._store.create_playlist(name)
            if pl is not None:
                self._selected_pl_id = pl.id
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
            if self._store.rename_playlist(pl.id, name):
                self._notify_changed()

        _prompt_name_dialog(
            self._parent_window(),
            title=_("Rename playlist"),
            initial=pl.name,
            confirm_label=_("Save"),
            on_submit=_submit,
        )

    def _delete_playlist(self, pl: AudioPlaylist) -> None:
        removed = self._store.delete_playlist(pl.id)
        if removed is not None:
            if self._selected_pl_id == pl.id:
                self._selected_pl_id = None
            if self._on_toast is not None:
                self._on_toast(_('Deleted "{0}"').format(pl.name))
            self._notify_changed()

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

        title = Gtk.Label(label=pl.name)
        title.add_css_class("erm-station-name")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        hdr.append(title)

        ren_btn = Gtk.Button(label="✎")
        ren_btn.add_css_class("erm-collapse-btn")
        ren_btn.set_focus_on_click(False)
        ren_btn.set_tooltip_text(_("Rename"))
        ren_btn.connect("clicked", lambda _b: self._rename_playlist(pl))
        hdr.append(ren_btn)
        self._content.append(hdr)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions.set_margin_start(8)
        actions.set_margin_end(8)
        play_btn = Gtk.Button(label=f"▶ {_('Play')}")
        play_btn.add_css_class("erm-btn")
        play_btn.add_css_class("accent")
        play_btn.set_focus_on_click(False)
        play_btn.set_sensitive(bool(pl.items))
        play_btn.connect("clicked", lambda _b: self._on_play_playlist(pl.id))
        actions.append(play_btn)

        if self._active_pl_id == pl.id:
            prev_btn = Gtk.Button(label="⏮")
            prev_btn.add_css_class("erm-btn")
            prev_btn.set_focus_on_click(False)
            prev_btn.connect("clicked", lambda _b: self._on_play_prev())
            actions.append(prev_btn)

            next_btn = Gtk.Button(label="⏭")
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

            meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            meta.set_hexpand(True)
            tl = Gtk.Label(label=entry.title)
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
            sl = Gtk.Label(label=" · ".join(parts))
            sl.add_css_class("erm-station-meta")
            sl.set_xalign(0.0)
            sl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(sl)
            row.append(meta)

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
        if self._store.move_entry(playlist_id, old_idx, new_idx):
            self._notify_changed()

    def _remove_entry(self, playlist_id: str, entry: AudioPlaylistEntry) -> None:
        removed = self._store.remove_entry(playlist_id, entry.id)
        if removed is not None:
            if self._on_toast is not None:
                self._on_toast(_('Removed "{0}"').format(entry.title))
            self._notify_changed()
