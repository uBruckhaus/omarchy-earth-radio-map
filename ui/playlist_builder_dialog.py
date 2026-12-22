"""Interactive GTK4 Playlist Builder & Preview dialog (Omarchy Audio Atlas).

Zero outbound requests fire on open; searches run only after explicit click on
**Search & Preview** or **Search more**. Every untrusted label uses plain text
(`set_use_markup(False)`) and every `Gtk.Entry` uses `guard_text_field`.
"""

from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.i18n import _
from radio.ask_ai import PlaylistAction, TrackSpec, run_in_background
from radio.playlists import AudioPlaylist, AudioPlaylistEntry, MAX_PLAYLIST_NAME_LEN
from ui.input_guard import guard_text_field


def _fmt_dur(sec: int) -> str:
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m" if h > 0 else f"{m}:{s:02d}"


class PlaylistBuilderDialog(Gtk.Window):
    """Modal GTK4 window for Preview → Select → Name → Refine → Atomic Save."""

    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        playlists: list[AudioPlaylist],
        spotify_connected: bool,
        apple_api_configured: bool,
        on_search: Callable[..., dict[str, Any]],
        on_commit_create: Callable[[str, list[AudioPlaylistEntry]], Any],
        on_commit_append: Callable[[str, list[AudioPlaylistEntry]], Any],
        on_audition: Callable[[AudioPlaylistEntry], None] | None = None,
        initial_action: PlaylistAction | None = None,
        target_playlist_id: str | None = None,
        on_done: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_title(_("Playlist builder"))
        self.set_default_size(740, 620)
        self.set_modal(True)
        if parent is not None:
            self.set_transient_for(parent)

        self._playlists = list(playlists)
        self._spotify_connected = spotify_connected
        self._apple_api_configured = apple_api_configured
        self._on_search = on_search
        self._on_commit_create = on_commit_create
        self._on_commit_append = on_commit_append
        self._on_audition = on_audition
        self._on_done = on_done

        self._search_gen = 0
        self._searching = False
        self._has_searched = False
        self._candidates: list[dict[str, Any]] = []
        self._candidate_keys: set[str] = set()
        self._selected_keys: set[str] = set()
        self._artists: list[str] = list(initial_action.artists) if initial_action else []
        self._titles: list[str] = list(initial_action.titles) if initial_action else []
        self._genres: list[str] = list(initial_action.genres) if initial_action else []
        self._tracks: list[TrackSpec] = list(initial_action.tracks) if initial_action else []
        self._podcast_queries: list[str] = list(initial_action.podcast_queries) if initial_action else []
        self._streaming_queries: list[str] = list(initial_action.streaming_queries) if initial_action else []
        self._limit = max(1, min(30, initial_action.limit if initial_action else 15))

        if target_playlist_id and any(p.id == target_playlist_id for p in self._playlists):
            self._create_new = False
            self._target_id: str | None = target_playlist_id
        elif initial_action and initial_action.action == "add_items":
            self._create_new = False
            matches = [
                p for p in self._playlists if p.name.strip().lower() == initial_action.target_playlist.strip().lower()
            ]
            self._target_id = matches[0].id if len(matches) == 1 else None
        else:
            self._create_new = True
            self._target_id = self._playlists[0].id if self._playlists else None

        self._initial_name = (
            initial_action.name
            if initial_action and initial_action.name
            else (initial_action.target_playlist if initial_action and self._create_new else "")
        )

        self._providers: set[str] = set()
        if initial_action and initial_action.providers:
            self._providers.update(initial_action.providers)
        else:
            if spotify_connected:
                self._providers.add("spotify")
            self._providers.add("apple_music")
            if self._podcast_queries:
                self._providers.add("podcasts")

        self._build_ui()
        self.connect("close-request", self._on_close_request)

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._search_gen += 1
        return False

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(14)
        root.set_margin_bottom(14)
        root.set_margin_start(16)
        root.set_margin_end(16)

        # Destination toggle
        dest_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._new_btn = Gtk.ToggleButton(label=_("New playlist"))
        self._exist_btn = Gtk.ToggleButton(label=_("Existing playlist"))
        self._new_btn.set_active(self._create_new)
        self._exist_btn.set_active(not self._create_new)
        self._exist_btn.set_sensitive(bool(self._playlists))
        self._new_btn.connect("toggled", self._on_dest_toggled)
        self._exist_btn.connect("toggled", self._on_dest_toggled)
        dest_row.append(self._new_btn)
        dest_row.append(self._exist_btn)
        root.append(dest_row)

        # Name entry / existing dropdown
        self._name_entry = Gtk.Entry()
        self._name_entry.set_placeholder_text(_("Playlist name"))
        self._name_entry.set_max_length(MAX_PLAYLIST_NAME_LEN)
        self._name_entry.set_text(self._initial_name)
        guard_text_field(self._name_entry, max_length=MAX_PLAYLIST_NAME_LEN)
        self._name_entry.connect("changed", lambda _e: self._sync_save_state())
        self._name_entry.set_visible(self._create_new)
        root.append(self._name_entry)

        self._dropdown_ids: list[str | None] = []
        pl_labels: list[str] = []
        if self._playlists and not self._create_new and self._target_id is None:
            self._dropdown_ids.append(None)
            pl_labels.append(_("Select playlist"))
        for p in self._playlists:
            self._dropdown_ids.append(p.id)
            pl_labels.append(f"{p.name} ({len(p.items)})")
        self._exist_dropdown = Gtk.DropDown.new_from_strings(pl_labels or [_("No playlists yet")])
        if self._target_id and self._target_id in self._dropdown_ids:
            self._exist_dropdown.set_selected(self._dropdown_ids.index(self._target_id))
        else:
            self._exist_dropdown.set_selected(0)
        self._exist_dropdown.connect("notify::selected", self._on_existing_changed)
        self._exist_dropdown.set_visible(not self._create_new)
        root.append(self._exist_dropdown)

        # Providers row
        prov_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._sp_chk = Gtk.ToggleButton(
            label="Spotify" if self._spotify_connected else _("Spotify (disconnected)")
        )
        self._sp_chk.set_sensitive(self._spotify_connected)
        self._sp_chk.set_active("spotify" in self._providers and self._spotify_connected)
        self._am_chk = Gtk.ToggleButton(
            label="Apple Music" if self._apple_api_configured else _("Apple Music · Public")
        )
        self._am_chk.set_active("apple_music" in self._providers)
        self._pod_chk = Gtk.ToggleButton(label=_("Podcasts"))
        self._pod_chk.set_active("podcasts" in self._providers)
        self._lim_vals = sorted({10, 15, 20, 30, self._limit})
        self._limit_dd = Gtk.DropDown.new_from_strings([str(v) for v in self._lim_vals])
        self._limit_dd.set_selected(self._lim_vals.index(self._limit))
        prov_row.append(self._sp_chk)
        prov_row.append(self._am_chk)
        prov_row.append(self._pod_chk)
        prov_row.append(self._limit_dd)
        root.append(prov_row)

        # Criteria flowbox
        self._crit_flow = Gtk.FlowBox()
        self._crit_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._crit_flow.set_row_spacing(4)
        self._crit_flow.set_column_spacing(6)
        root.append(self._crit_flow)
        self._refresh_criteria_chips()

        # Add / refine + Search & Preview button
        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._crit_kind_dd = Gtk.DropDown.new_from_strings(
            [_("Artist"), _("Title"), _("Genre"), _("Keywords"), _("Podcast")]
        )
        self._crit_entry = Gtk.Entry()
        self._crit_entry.set_hexpand(True)
        self._crit_entry.set_placeholder_text(_("Add artist, title or genre…"))
        guard_text_field(self._crit_entry, max_length=120)
        self._crit_entry.connect("activate", lambda _e: self._on_search_clicked())
        self._search_btn = Gtk.Button(label=_("Search & Preview"))
        self._search_btn.add_css_class("erm-btn")
        self._search_btn.add_css_class("accent")
        self._search_btn.connect("clicked", lambda _b: self._on_search_clicked())
        search_row.append(self._crit_kind_dd)
        search_row.append(self._crit_entry)
        search_row.append(self._search_btn)
        root.append(search_row)

        disc = Gtk.Label(
            label=_("Selected artists, titles and genres will be sent to the chosen services.")
        )
        disc.add_css_class("erm-dim")
        disc.set_xalign(0.0)
        disc.set_wrap(True)
        root.append(disc)

        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.set_use_markup(False)
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.add_css_class("erm-dim")
        root.append(self._status_lbl)

        # Toolbar for results
        res_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._filter_entry = Gtk.Entry()
        self._filter_entry.set_hexpand(True)
        self._filter_entry.set_placeholder_text(_("Filter results…"))
        guard_text_field(self._filter_entry, max_length=100)
        self._filter_entry.connect("changed", lambda _e: self._render_results())
        sel_all_btn = Gtk.Button(label=_("Select all"))
        sel_all_btn.connect("clicked", lambda _b: self._set_all_visible(True))
        clr_all_btn = Gtk.Button(label=_("Clear selection"))
        clr_all_btn.connect("clicked", lambda _b: self._set_all_visible(False))
        res_bar.append(self._filter_entry)
        res_bar.append(sel_all_btn)
        res_bar.append(clr_all_btn)
        root.append(res_bar)

        # Scrollable results
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll.set_child(self._results_box)
        root.append(scroll)

        # Footer buttons
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._empty_btn = Gtk.Button(label=_("Create empty"))
        self._empty_btn.connect("clicked", lambda _b: self._commit(allow_empty=True))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self._save_btn = Gtk.Button(label=_("Save playlist ({0})").format(0))
        self._save_btn.add_css_class("erm-btn")
        self._save_btn.add_css_class("accent")
        self._save_btn.connect("clicked", lambda _b: self._commit(allow_empty=False))
        footer.append(self._empty_btn)
        footer.append(spacer)
        footer.append(cancel_btn)
        footer.append(self._save_btn)
        root.append(footer)

        self.set_child(root)
        self._render_results()
        self._sync_save_state()

    def _saved_keys_for_destination(self) -> set[str]:
        if self._create_new or not self._target_id:
            return set()
        pl = next((p for p in self._playlists if p.id == self._target_id), None)
        if pl is None:
            return set()
        return {e.dedupe_key for e in pl.items}

    def _recompute_already_saved(self) -> None:
        saved_keys = self._saved_keys_for_destination()
        for c in self._candidates:
            dk = c["entry"].dedupe_key
            is_saved = dk in saved_keys
            c["already_saved"] = is_saved
            if is_saved:
                self._selected_keys.discard(dk)

    def _on_dest_toggled(self, btn: Gtk.ToggleButton) -> None:
        if not btn.get_active():
            return
        is_new = btn is self._new_btn
        self._create_new = is_new
        if is_new:
            self._exist_btn.set_active(False)
        else:
            self._new_btn.set_active(False)
        self._name_entry.set_visible(is_new)
        self._exist_dropdown.set_visible(not is_new)
        self._empty_btn.set_visible(is_new)
        self._recompute_already_saved()
        self._render_results()
        self._sync_save_state()

    def _on_existing_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        idx = int(self._exist_dropdown.get_selected())
        if 0 <= idx < len(self._dropdown_ids):
            self._target_id = self._dropdown_ids[idx]
        else:
            self._target_id = None
        self._recompute_already_saved()
        self._render_results()
        self._sync_save_state()

    def _active_providers(self) -> list[str]:
        out: list[str] = []
        if self._sp_chk.get_active() and self._spotify_connected:
            out.append("spotify")
        if self._am_chk.get_active():
            out.append("apple_music")
        if self._pod_chk.get_active():
            out.append("podcasts")
        return out

    def _selected_limit(self) -> int:
        idx = int(self._limit_dd.get_selected())
        return self._lim_vals[idx] if 0 <= idx < len(self._lim_vals) else 15

    def _refresh_criteria_chips(self) -> None:
        while (child := self._crit_flow.get_first_child()) is not None:
            self._crit_flow.remove(child)

        def _chip(text: str, on_remove: Callable[[], None]) -> None:
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            lbl = Gtk.Label(label="")
            lbl.set_use_markup(False)
            lbl.set_text(text)
            xbtn = Gtk.Button(label="×")
            xbtn.set_focus_on_click(False)
            xbtn.connect("clicked", lambda _b: (on_remove(), self._refresh_criteria_chips()))
            box.append(lbl)
            box.append(xbtn)
            self._crit_flow.append(box)

        for sp in list(self._tracks):
            _chip(f"{sp.artist} – {sp.title}", lambda s=sp: self._tracks.remove(s))
        for a in list(self._artists):
            _chip(f"{_('Artist')}: {a}", lambda v=a: self._artists.remove(v))
        for t in list(self._titles):
            _chip(f"{_('Title')}: {t}", lambda v=t: self._titles.remove(v))
        for g in list(self._genres):
            _chip(f"{_('Genre')}: {g}", lambda v=g: self._genres.remove(v))
        for q in list(self._streaming_queries):
            _chip(q, lambda v=q: self._streaming_queries.remove(v))
        for q in list(self._podcast_queries):
            _chip(f"{_('Podcast')}: {q}", lambda v=q: self._podcast_queries.remove(v))

    def _consume_crit_entry(self) -> tuple[str, str]:
        val = self._crit_entry.get_text().strip()
        if not val:
            return "", ""
        kinds = ["artist", "title", "genre", "text", "podcast"]
        idx = int(self._crit_kind_dd.get_selected())
        kind = kinds[idx] if 0 <= idx < len(kinds) else "artist"
        target_list = {
            "artist": self._artists,
            "title": self._titles,
            "genre": self._genres,
            "text": self._streaming_queries,
            "podcast": self._podcast_queries,
        }[kind]
        if not any(x.lower() == val.lower() for x in target_list):
            target_list.append(val)
        if kind == "podcast":
            self._pod_chk.set_active(True)
        self._crit_entry.set_text("")
        self._refresh_criteria_chips()
        return kind, val

    def _on_search_clicked(self) -> None:
        if self._searching:
            return
        added_kind, added_val = self._consume_crit_entry()
        providers = self._active_providers()
        if not providers:
            self._status_lbl.set_text(_("Choose at least one source."))
            return
        was_searched = self._has_searched
        refine_only = was_searched and bool(added_val)
        if not refine_only and not (
            self._artists or self._titles or self._genres or self._tracks or self._podcast_queries or self._streaming_queries
        ):
            self._status_lbl.set_text(_("Add artists, titles or genres and click Search & Preview."))
            return

        self._search_gen += 1
        gen = self._search_gen
        self._searching = True
        self._search_btn.set_sensitive(False)
        self._status_lbl.set_text(_("Searching…"))
        lim = self._selected_limit()
        tid = None if self._create_new else self._target_id

        if refine_only:
            kwargs: dict[str, Any] = {
                "target_playlist_id": tid,
                "artists": (added_val,) if added_kind == "artist" else (),
                "titles": (added_val,) if added_kind == "title" else (),
                "genres": (added_val,) if added_kind == "genre" else (),
                "podcast_queries": (added_val,) if added_kind == "podcast" else (),
                "streaming_queries": (added_val,) if added_kind == "text" else (),
                "providers": ("podcasts",) if added_kind == "podcast" else tuple(providers),
                "limit": lim,
            }
        else:
            kwargs = {
                "target_playlist_id": tid,
                "artists": tuple(self._artists),
                "titles": tuple(self._titles),
                "genres": tuple(self._genres),
                "tracks": tuple(self._tracks),
                "podcast_queries": tuple(self._podcast_queries),
                "streaming_queries": tuple(self._streaming_queries),
                "providers": tuple(providers),
                "limit": lim,
            }

        def worker() -> dict[str, Any]:
            return self._on_search(**kwargs)

        def done(res: Any, err: BaseException | None) -> None:
            def _apply() -> bool:
                if gen != self._search_gen:
                    return False
                self._searching = False
                self._search_btn.set_sensitive(True)
                self._has_searched = True
                self._search_btn.set_label(_("Search more"))
                if err is not None or not isinstance(res, dict):
                    self._status_lbl.set_text(_("Search failed."))
                    return False
                cands = res.get("candidates") or []
                if not (refine_only or was_searched):
                    self._candidates.clear()
                    self._candidate_keys.clear()
                    self._selected_keys.clear()
                saved_keys = self._saved_keys_for_destination()
                for c in cands:
                    dk = c["entry"].dedupe_key
                    if dk not in self._candidate_keys:
                        self._candidate_keys.add(dk)
                        item = dict(c)
                        is_saved = dk in saved_keys
                        item["already_saved"] = is_saved
                        self._candidates.append(item)
                        if not is_saved:
                            self._selected_keys.add(dk)
                errs = res.get("errors") or []
                self._status_lbl.set_text(" · ".join(errs) if errs else "")
                self._render_results()
                self._sync_save_state()
                return False

            GLib.idle_add(_apply)

        run_in_background(worker, done)

    def _visible_candidates(self) -> list[dict[str, Any]]:
        q = self._filter_entry.get_text().strip().lower()
        if not q:
            return self._candidates
        return [
            c
            for c in self._candidates
            if q in f"{c['entry'].title} {c['entry'].subtitle} {c.get('source_label', '')}".lower()
        ]

    def _set_all_visible(self, select: bool) -> None:
        for c in self._visible_candidates():
            if c.get("already_saved"):
                continue
            dk = c["entry"].dedupe_key
            if select:
                self._selected_keys.add(dk)
            else:
                self._selected_keys.discard(dk)
        self._render_results()
        self._sync_save_state()

    def _render_results(self) -> None:
        while (child := self._results_box.get_first_child()) is not None:
            self._results_box.remove(child)
        vis = self._visible_candidates()
        if not vis:
            empty = Gtk.Label(
                label=_("No matching tracks or episodes found.")
                if self._has_searched
                else _("Add artists, titles or genres and click Search & Preview.")
            )
            empty.add_css_class("erm-dim")
            empty.set_margin_top(24)
            self._results_box.append(empty)
            return

        for c in vis:
            entry: AudioPlaylistEntry = c["entry"]
            dk = entry.dedupe_key
            already = bool(c.get("already_saved"))
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.add_css_class("erm-station-row")
            chk = Gtk.CheckButton()
            chk.set_active(not already and dk in self._selected_keys)
            chk.set_sensitive(not already)

            def _toggle(b: Gtk.CheckButton, k: str = dk) -> None:
                if b.get_active():
                    self._selected_keys.add(k)
                else:
                    self._selected_keys.discard(k)
                self._sync_save_state()

            chk.connect("toggled", _toggle)
            row.append(chk)

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            vbox.set_hexpand(True)
            t_lbl = Gtk.Label(label="")
            t_lbl.set_use_markup(False)
            t_lbl.set_text(entry.title)
            t_lbl.set_xalign(0.0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_parts = [p for p in (entry.subtitle, c.get("source_label", ""), _fmt_dur(entry.duration_sec)) if p]
            if already:
                meta_parts.append(_("Saved"))
            s_lbl = Gtk.Label(label="")
            s_lbl.set_use_markup(False)
            s_lbl.set_text(" · ".join(meta_parts))
            s_lbl.set_xalign(0.0)
            s_lbl.add_css_class("erm-dim")
            s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            vbox.append(t_lbl)
            vbox.append(s_lbl)
            row.append(vbox)

            if self._on_audition is not None:
                play_btn = Gtk.Button(label="▶" if entry.kind == "podcast_episode" else "↗")
                play_btn.set_focus_on_click(False)
                play_btn.connect("clicked", lambda _b, e=entry: self._on_audition(e))  # type: ignore[misc]
                row.append(play_btn)

            self._results_box.append(row)

    def _sync_save_state(self) -> None:
        cnt = sum(
            1 for c in self._candidates if not c.get("already_saved") and c["entry"].dedupe_key in self._selected_keys
        )
        name_ok = bool(self._name_entry.get_text().strip()) if self._create_new else (self._target_id is not None)
        self._save_btn.set_sensitive(name_ok and cnt > 0)
        self._empty_btn.set_visible(self._create_new and cnt == 0)
        self._empty_btn.set_sensitive(name_ok)
        self._save_btn.set_label(
            _("Save playlist ({0})").format(cnt) if self._create_new else _("Add {0} selected").format(cnt)
        )

    def _commit(self, *, allow_empty: bool) -> None:
        entries = [
            c["entry"]
            for c in self._candidates
            if not c.get("already_saved") and c["entry"].dedupe_key in self._selected_keys
        ]
        if not allow_empty and not entries:
            return
        if self._create_new:
            name = self._name_entry.get_text().strip()
            if not name:
                return
            res = self._on_commit_create(name, entries)
        else:
            if not self._target_id:
                return
            res = self._on_commit_append(self._target_id, entries)
        if getattr(res, "ok", False):
            if self._on_done is not None:
                self._on_done(res)
            self.close()
        else:
            self._status_lbl.set_text(str(getattr(res, "message", _("Could not save playlist."))))
