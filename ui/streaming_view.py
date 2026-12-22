"""Music streaming services view (Spotify, Apple Music, Amazon Music, MPRIS)."""

from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.i18n import _
from radio.podcasts import parse_apple_podcast_url
from radio.streaming import (
    AmazonMusicHelper,
    AppleMusicClient,
    SpotifyClient,
    StreamingFavoritesStore,
    StreamingItem,
)
from radio.topic_search import format_duration
from .input_guard import guard_text_field


def _provider_label(provider: str) -> str:
    if provider == "spotify":
        return "Spotify"
    if provider == "apple_music":
        return "Apple Music"
    if provider == "amazon_music":
        return "Amazon Music"
    if provider == "mpris":
        return "MPRIS"
    return provider.title()


def _clear_box(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


class StreamingView(Gtk.Box):
    """Full-app Music view for Spotify, Apple Music, Amazon Music, and MPRIS playback."""

    def __init__(
        self,
        *,
        favorites_store: StreamingFavoritesStore,
        spotify_client: SpotifyClient,
        apple_client: AppleMusicClient,
        on_play_item: Callable[[StreamingItem], None],
        on_schedule_item: Callable[[StreamingItem], None],
        on_favorites_changed: Callable[[], None],
        on_mpris_prev: Callable[[], None],
        on_mpris_play_pause: Callable[[], None],
        on_mpris_next: Callable[[], None],
        on_mpris_refresh: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_add_to_playlist: Callable[[StreamingItem], None] | None = None,
        on_add_spotify_queue: Callable[[StreamingItem], None] | None = None,
        on_open_apple_podcast_url: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_margin_top(14)
        self.set_margin_bottom(14)
        self.set_margin_start(16)
        self.set_margin_end(16)

        self._fav_store = favorites_store
        self._spotify = spotify_client
        self._apple = apple_client
        self._on_play_item = on_play_item
        self._on_schedule_item = on_schedule_item
        self._on_favorites_changed = on_favorites_changed
        self._on_mpris_prev = on_mpris_prev
        self._on_mpris_play_pause = on_mpris_play_pause
        self._on_mpris_next = on_mpris_next
        self._on_mpris_refresh = on_mpris_refresh
        self._on_open_settings = on_open_settings
        self._on_add_to_playlist = on_add_to_playlist
        self._on_add_spotify_queue = on_add_spotify_queue
        self._on_open_apple_podcast_url = on_open_apple_podcast_url

        self._active_now: dict[str, Any] | None = None
        self._spotify_items: list[StreamingItem] = []
        self._spotify_episodes: list[StreamingItem] = []
        self._expanded_show_id: str | None = None
        self._show_episodes: list[StreamingItem] = []
        self._show_ep_seq = 0
        self._apple_items: list[StreamingItem] = []
        self._search_results: list[StreamingItem] = []
        self._search_seq = 0
        self._loading = False

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title = Gtk.Label(label=_("MUSIC SERVICES"))
        title.add_css_class("erm-section-title")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        hdr.append(title)

        refresh_btn = Gtk.Button(label=_("Refresh"))
        refresh_btn.add_css_class("erm-btn")
        refresh_btn.set_focus_on_click(False)
        refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        hdr.append(refresh_btn)

        settings_btn = Gtk.Button(label=_("Settings"))
        settings_btn.add_css_class("erm-btn")
        settings_btn.set_focus_on_click(False)
        settings_btn.connect("clicked", lambda _b: self._on_open_settings())
        hdr.append(settings_btn)
        self.append(hdr)

        # Active MPRIS / Spotify Connect Player Card
        now_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        now_card.add_css_class("erm-card")
        now_meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        now_meta.set_hexpand(True)
        self._now_provider = Gtk.Label(label=_("No active media player"))
        self._now_provider.add_css_class("erm-muted")
        self._now_provider.set_xalign(0.0)
        now_meta.append(self._now_provider)

        self._now_title = Gtk.Label(label=_("Nothing playing"))
        self._now_title.add_css_class("erm-station-name")
        self._now_title.set_xalign(0.0)
        self._now_title.set_ellipsize(Pango.EllipsizeMode.END)
        now_meta.append(self._now_title)

        self._now_artist = Gtk.Label(label="")
        self._now_artist.add_css_class("erm-station-meta")
        self._now_artist.set_xalign(0.0)
        self._now_artist.set_ellipsize(Pango.EllipsizeMode.END)
        now_meta.append(self._now_artist)
        now_card.append(now_meta)

        ctrl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl_box.set_valign(Gtk.Align.CENTER)
        prev_btn = Gtk.Button(label="⏮")
        prev_btn.add_css_class("erm-btn")
        prev_btn.set_focus_on_click(False)
        prev_btn.set_tooltip_text(_("Previous track"))
        prev_btn.connect("clicked", lambda _b: self._on_mpris_prev())
        ctrl_box.append(prev_btn)

        self._now_play_btn = Gtk.Button(label="▶")
        self._now_play_btn.add_css_class("erm-btn")
        self._now_play_btn.set_focus_on_click(False)
        self._now_play_btn.set_tooltip_text(_("Play / Pause"))
        self._now_play_btn.connect("clicked", lambda _b: self._on_mpris_play_pause())
        ctrl_box.append(self._now_play_btn)

        next_btn = Gtk.Button(label="⏭")
        next_btn.add_css_class("erm-btn")
        next_btn.set_focus_on_click(False)
        next_btn.set_tooltip_text(_("Next track"))
        next_btn.connect("clicked", lambda _b: self._on_mpris_next())
        ctrl_box.append(next_btn)

        sync_btn = Gtk.Button(label="↻")
        sync_btn.add_css_class("erm-btn")
        sync_btn.set_focus_on_click(False)
        sync_btn.set_tooltip_text(_("Refresh player status"))
        sync_btn.connect("clicked", lambda _b: self._on_mpris_refresh())
        ctrl_box.append(sync_btn)
        now_card.append(ctrl_box)
        self.append(now_card)

        # Search + Amazon Music Quick-Add Row
        tools_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        tools_box.add_css_class("erm-card")

        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text(_("Search Spotify & Apple Music…"))
        self._search_entry.set_hexpand(True)
        guard_text_field(self._search_entry)
        self._search_entry.connect("activate", lambda _e: self._run_search())
        search_row.append(self._search_entry)

        search_btn = Gtk.Button(label=_("Search"))
        search_btn.add_css_class("erm-btn")
        search_btn.set_focus_on_click(False)
        search_btn.connect("clicked", lambda _b: self._run_search())
        search_row.append(search_btn)
        tools_box.append(search_row)

        amz_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._amz_url_entry = Gtk.Entry()
        self._amz_url_entry.set_placeholder_text("https://music.amazon.com/...")
        self._amz_url_entry.set_hexpand(True)
        guard_text_field(self._amz_url_entry, max_length=1024)
        amz_row.append(self._amz_url_entry)

        self._amz_title_entry = Gtk.Entry()
        self._amz_title_entry.set_placeholder_text(_("Title (optional)"))
        self._amz_title_entry.set_size_request(160, -1)
        guard_text_field(self._amz_title_entry)
        amz_row.append(self._amz_title_entry)

        amz_add_btn = Gtk.Button(label=_("Add Amazon Music"))
        amz_add_btn.add_css_class("erm-btn")
        amz_add_btn.set_focus_on_click(False)
        amz_add_btn.connect("clicked", lambda _b: self._on_add_amazon_music())
        amz_row.append(amz_add_btn)
        tools_box.append(amz_row)

        self._amz_err_lbl = Gtk.Label(label="")
        self._amz_err_lbl.add_css_class("erm-error-text")
        self._amz_err_lbl.set_xalign(0.0)
        self._amz_err_lbl.set_visible(False)
        tools_box.append(self._amz_err_lbl)

        if self._on_open_apple_podcast_url is not None:
            ap_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self._ap_entry = Gtk.Entry()
            self._ap_entry.set_placeholder_text("https://podcasts.apple.com/... (no sign-in needed)")
            self._ap_entry.set_hexpand(True)
            guard_text_field(self._ap_entry, max_length=1024)
            self._ap_entry.connect("activate", lambda _e: self._on_submit_apple_podcast())
            ap_row.append(self._ap_entry)
            ap_btn = Gtk.Button(label=_("Add Apple Podcast"))
            ap_btn.add_css_class("erm-btn")
            ap_btn.set_focus_on_click(False)
            ap_btn.connect("clicked", lambda _b: self._on_submit_apple_podcast())
            ap_row.append(ap_btn)
            tools_box.append(ap_row)
        else:
            self._ap_entry = None
        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.add_css_class("erm-station-meta")
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_visible(False)
        tools_box.append(self._status_lbl)
        self.append(tools_box)

        # Scrollable Content List
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        scroll.set_child(self._list_box)
        self.append(scroll)

        self.rebuild()

    def set_active_playback(self, info: dict[str, Any] | None) -> None:
        self._active_now = dict(info) if info else None
        if not info or not info.get("title"):
            self._now_provider.set_text(_("No active media player"))
            self._now_title.set_text(_("Nothing playing"))
            self._now_artist.set_text("")
            self._now_play_btn.set_label("▶")
            return
        prov = _provider_label(str(info.get("provider") or "mpris"))
        state = _("Playing") if info.get("playing") else _("Paused")
        self._now_provider.set_text(f"{prov} · {state}")
        self._now_title.set_text(str(info.get("title") or ""))
        self._now_artist.set_text(str(info.get("artist") or info.get("album") or ""))
        self._now_play_btn.set_label("⏸" if info.get("playing") else "▶")

    def refresh_all(self) -> None:
        self._on_mpris_refresh()
        self._load_libraries_async()

    def _load_libraries_async(self) -> None:
        self._lib_seq = getattr(self, "_lib_seq", 0) + 1
        seq = self._lib_seq
        self._loading = True
        self._status_lbl.set_text(_("Loading music libraries…"))
        self._status_lbl.set_visible(True)

        def _worker() -> None:
            sp_items: list[StreamingItem] = []
            sp_eps: list[StreamingItem] = []
            am_items: list[StreamingItem] = []
            errors: list[str] = []
            try:
                if self._spotify.is_connected():
                    sp_items.extend(self._spotify.get_playlists(limit=15))
                    sp_items.extend(self._spotify.get_saved_tracks(limit=15))
                    sp_items.extend(self._spotify.get_saved_shows(limit=10))
                    sp_eps.extend(self._spotify.get_saved_episodes(limit=15))
            except Exception as exc:
                errors.append(f"Spotify: {exc}")
            try:
                if self._apple.is_configured():
                    am_items.extend(self._apple.get_library_playlists(limit=15))
            except Exception as exc:
                errors.append(f"Apple Music: {exc}")
            GLib.idle_add(self._on_libraries_loaded, seq, sp_items, sp_eps, am_items, errors)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_libraries_loaded(
        self,
        seq: int,
        sp_items: list[StreamingItem],
        sp_eps: list[StreamingItem],
        am_items: list[StreamingItem],
        errors: list[str] | None = None,
    ) -> bool:
        if seq != getattr(self, "_lib_seq", 0):
            return False
        self._loading = False
        self._spotify_items = sp_items
        self._spotify_episodes = sp_eps
        self._apple_items = am_items
        if errors:
            self._status_lbl.set_text(" · ".join(errors))
            self._status_lbl.set_visible(True)
        else:
            self._status_lbl.set_visible(False)
        self.rebuild()
        return False

    def _run_search(self) -> None:
        query = self._search_entry.get_text().strip()
        self._search_seq += 1
        seq = self._search_seq
        if not query:
            self._search_results = []
            self._status_lbl.set_visible(False)
            self.rebuild()
            return
        self._status_lbl.set_text(_("Searching…"))
        self._status_lbl.set_visible(True)

        def _worker() -> None:
            results: list[StreamingItem] = []
            errors: list[str] = []
            try:
                if self._spotify.is_connected():
                    results.extend(self._spotify.search(query, limit=10))
            except Exception as exc:
                errors.append(f"Spotify: {exc}")
            try:
                if self._apple.is_configured():
                    results.extend(self._apple.search_catalog(query, limit=10))
            except Exception as exc:
                errors.append(f"Apple Music: {exc}")
            GLib.idle_add(self._on_search_done, seq, results, errors)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_search_done(
        self,
        seq: int,
        results: list[StreamingItem],
        errors: list[str] | None = None,
    ) -> bool:
        if seq != self._search_seq:
            return False
        self._search_results = results
        if errors:
            self._status_lbl.set_text(" · ".join(errors))
            self._status_lbl.set_visible(True)
        else:
            self._status_lbl.set_visible(False)
        self.rebuild()
        return False

    def _on_add_amazon_music(self) -> None:
        url = self._amz_url_entry.get_text().strip()
        title = self._amz_title_entry.get_text().strip()
        item = AmazonMusicHelper.item_from_url(url, title=title)
        if item is None:
            self._amz_err_lbl.set_text(_("Please enter a valid https://music.amazon.* URL."))
            self._amz_err_lbl.set_visible(True)
            return
        self._amz_err_lbl.set_visible(False)
        self._fav_store.add(item)
        self._amz_url_entry.set_text("")
        self._amz_title_entry.set_text("")
        self._on_favorites_changed()
        self.rebuild()

    def _on_submit_apple_podcast(self) -> None:
        if self._ap_entry is None or self._on_open_apple_podcast_url is None:
            return
        url = self._ap_entry.get_text().strip()
        if parse_apple_podcast_url(url) is None:
            self._amz_err_lbl.set_text(_("Please enter a valid https://podcasts.apple.com/ URL."))
            self._amz_err_lbl.set_visible(True)
            return
        self._amz_err_lbl.set_visible(False)
        self._ap_entry.set_text("")
        self._on_open_apple_podcast_url(url)

    def _toggle_show_episodes(self, item: StreamingItem) -> None:
        if self._expanded_show_id == item.id:
            self._expanded_show_id = None
            self._show_episodes = []
            self._show_ep_seq += 1
            self._status_lbl.set_visible(False)
            self.rebuild()
            return
        self._expanded_show_id = item.id
        self._show_episodes = []
        self._show_ep_seq += 1
        seq = self._show_ep_seq
        self._status_lbl.set_text(_("Loading episodes…"))
        self._status_lbl.set_visible(True)

        def _worker() -> None:
            eps: list[StreamingItem] = []
            err: str | None = None
            try:
                eps = self._spotify.get_show_episodes(item.uri, show_name=item.title, limit=25)
            except Exception as exc:
                err = f"Spotify: {exc}"
            GLib.idle_add(self._on_show_episodes_loaded, seq, item.id, eps, err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_show_episodes_loaded(
        self,
        seq: int,
        show_id: str,
        eps: list[StreamingItem],
        err: str | None = None,
    ) -> bool:
        if seq != self._show_ep_seq or self._expanded_show_id != show_id:
            return False
        self._show_episodes = eps
        if err:
            self._status_lbl.set_text(err)
            self._status_lbl.set_visible(True)
        else:
            self._status_lbl.set_visible(False)
        self.rebuild()
        return False

    def rebuild(self) -> None:
        _clear_box(self._list_box)

        if self._search_results:
            self._append_section(_("Search Results"), self._search_results)

        favs = self._fav_store.items
        if favs:
            self._append_section(_("Music Favorites"), favs)

        if self._spotify_items:
            self._append_section("Spotify", self._spotify_items)

        if self._spotify_episodes:
            self._append_section(_("Saved Spotify Episodes"), self._spotify_episodes)

        if self._apple_items:
            self._append_section("Apple Music", self._apple_items)

        if not (self._search_results or favs or self._spotify_items or self._spotify_episodes or self._apple_items):
            empty = Gtk.Label(
                label=_("Connect Spotify or Apple Music in Settings, or paste an Amazon Music link above.")
            )
            empty.add_css_class("erm-muted")
            empty.set_wrap(True)
            empty.set_xalign(0.5)
            empty.set_margin_top(24)
            self._list_box.append(empty)

    def _append_section(self, heading: str, items: list[StreamingItem]) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("erm-card")
        lbl = Gtk.Label(label=heading.upper())
        lbl.add_css_class("erm-section-title")
        lbl.set_xalign(0.0)
        card.append(lbl)

        for item in items:
            card.append(self._build_item_row(item))
            if item.id == self._expanded_show_id and item.provider == "spotify" and item.kind == "show":
                sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                sub_box.set_margin_start(18)
                for ep in self._show_episodes:
                    sub_box.append(self._build_item_row(ep))
                if self._show_episodes:
                    card.append(sub_box)
        self._list_box.append(card)

    def _build_item_row(self, item: StreamingItem) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("erm-station-row")

        meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        meta.set_hexpand(True)
        title = Gtk.Label(label=item.title)
        title.add_css_class("erm-station-name")
        title.set_xalign(0.0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        meta.append(title)

        sub_parts = [_provider_label(item.provider), item.kind]
        if item.subtitle:
            sub_parts.append(item.subtitle)
        if item.duration_sec > 0:
            sub_parts.append(format_duration(item.duration_sec))
        sub = Gtk.Label(label=" · ".join(sub_parts))
        sub.add_css_class("erm-station-meta")
        sub.set_xalign(0.0)
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        meta.append(sub)
        row.append(meta)

        if item.provider == "spotify" and item.kind == "show":
            ep_btn = Gtk.Button(label=_("Episodes"))
            ep_btn.add_css_class("erm-btn")
            ep_btn.set_focus_on_click(False)
            ep_btn.connect("clicked", lambda _b, it=item: self._toggle_show_episodes(it))
            row.append(ep_btn)

        play_btn = Gtk.Button(label="▶")
        play_btn.add_css_class("erm-btn")
        play_btn.set_focus_on_click(False)
        play_btn.set_tooltip_text(_("Play"))
        play_btn.connect("clicked", lambda _b, it=item: self._on_play_item(it))
        row.append(play_btn)

        if (
            self._on_add_spotify_queue is not None
            and item.provider == "spotify"
            and (item.uri.startswith("spotify:track:") or item.uri.startswith("spotify:episode:"))
        ):
            sq_btn = Gtk.Button(label="+Q")
            sq_btn.add_css_class("erm-btn")
            sq_btn.set_focus_on_click(False)
            sq_btn.set_tooltip_text(_("Add to Spotify queue"))
            sq_btn.connect("clicked", lambda _b, it=item: self._on_add_spotify_queue(it))  # type: ignore[misc]
            row.append(sq_btn)

        if self._on_add_to_playlist is not None:
            pl_btn = Gtk.Button(label="+PL")
            pl_btn.add_css_class("erm-btn")
            pl_btn.set_focus_on_click(False)
            pl_btn.set_tooltip_text(_("Add to playlist"))
            pl_btn.connect("clicked", lambda _b, it=item: self._on_add_to_playlist(it))  # type: ignore[misc]
            row.append(pl_btn)

        is_fav = self._fav_store.is_favorite(item.provider, item.id)
        fav_btn = Gtk.Button(label="★" if is_fav else "☆")
        fav_btn.add_css_class("erm-btn")
        fav_btn.set_focus_on_click(False)
        fav_btn.set_tooltip_text(_("Favorite"))
        fav_btn.connect("clicked", lambda _b, it=item: self._toggle_fav(it))
        row.append(fav_btn)

        sched_btn = Gtk.Button(label="⏰")
        sched_btn.add_css_class("erm-btn")
        sched_btn.set_focus_on_click(False)
        sched_btn.set_tooltip_text(_("Schedule"))
        sched_btn.connect("clicked", lambda _b, it=item: self._on_schedule_item(it))
        row.append(sched_btn)

        return row

    def _toggle_fav(self, item: StreamingItem) -> None:
        self._fav_store.toggle(item)
        self._on_favorites_changed()
        self.rebuild()
