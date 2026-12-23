"""Music streaming services view (Spotify, Apple Music, Amazon Music, MPRIS)."""

from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from radio.i18n import _
from radio.podcasts import parse_apple_podcast_url
from radio.streaming import (
    AmazonMusicHelper,
    AppleMusicClient,
    SpotifyClient,
    StreamingFavoritesStore,
    StreamingItem,
    _open_external_url,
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


def show_remote_playback_guide_dialog(
    parent: Gtk.Window | None,
    *,
    on_open_settings: Callable[[], None] | None = None,
) -> Gtk.Window:
    """Open a modal guide explaining how browsers and desktop music apps work with Radio."""
    is_overlay = parent is not None and parent.has_css_class("erm-overlay-window")
    win = Gtk.Window(
        title=_("How Remote Music Apps & Browsers Work"),
        transient_for=None if is_overlay else parent,
        modal=True,
    )
    win.set_default_size(560, 560)
    if not is_overlay:
        win.set_destroy_with_parent(True)
    win.add_css_class("erm-window")

    if parent is not None and not is_overlay:
        parent_hide_hid = parent.connect("hide", lambda _w: win.close())
        win.connect("destroy", lambda _w: parent.disconnect(parent_hide_hid) if parent.handler_is_connected(parent_hide_hid) else None)
    elif is_overlay and parent is not None:
        app = parent.get_application()
        yielder = getattr(app, "_yield_overlay_for_dialog", None)
        if callable(yielder):
            yielder(win)

    def _on_key(_ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            win.close()
            return True
        return False

    key_ctrl = Gtk.EventControllerKey()
    key_ctrl.connect("key-pressed", _on_key)
    win.add_controller(key_ctrl)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    root.set_margin_top(14)
    root.set_margin_bottom(14)
    root.set_margin_start(16)
    root.set_margin_end(16)

    hdr = Gtk.Label(label=_("How Remote Music Apps & Browsers Work"))
    hdr.set_use_markup(False)
    hdr.set_wrap(True)
    hdr.set_xalign(0.0)
    hdr.add_css_class("erm-section-title")
    root.append(hdr)

    scroll = Gtk.ScrolledWindow()
    scroll.set_vexpand(True)
    scroll.set_hexpand(True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

    def _add_section(title_text: str, lines: list[str]) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("erm-card")
        t_lbl = Gtk.Label(label=title_text)
        t_lbl.set_use_markup(False)
        t_lbl.set_wrap(True)
        t_lbl.set_xalign(0.0)
        t_lbl.add_css_class("erm-station-name")
        card.append(t_lbl)
        for line in lines:
            l_lbl = Gtk.Label(label=line)
            l_lbl.set_use_markup(False)
            l_lbl.set_wrap(True)
            l_lbl.set_xalign(0.0)
            l_lbl.add_css_class("erm-station-meta")
            card.append(l_lbl)
        body.append(card)

    _add_section(
        _("4 Quick Steps to Play Playlist Titles"),
        [
            _(
                "1. Sign in once: log in with your subscription in your browser (music.apple.com or open.spotify.com) or in a desktop music player (Cider, Apple Music app, or Spotify app)."
            ),
            _(
                "2. Build playlists in Radio: search songs in the Music tab, paste links, or use Ask AI to collect titles into your Playlists."
            ),
            _(
                "3. Click Play on any playlist title: Radio stops live radio and opens or starts that item in your browser or player app for full playback."
            ),
            _(
                "4. Control from Radio: keep MPRIS / Media bridge turned on in Settings › Music Services — Now Playing and Previous / Play-Pause / Next appear inside Radio automatically once music plays."
            ),
        ],
    )
    _add_section(
        _("Using Your Web Browser (Free)"),
        [
            _(
                "Stay signed in at music.apple.com, open.spotify.com, or music.amazon.com in your default browser. Clicking Play opens that song, album, or playlist so your subscription plays the full item."
            ),
            _(
                "Tip: If your browser blocks autoplay on new tabs, allow autoplay for music.apple.com or open.spotify.com in browser site settings (or click Play once on the opened page)."
            ),
            _(
                "Note: Browser logins stay private inside your browser, so the setup/token badge stays unchanged — when Apple Music or Spotify starts playing, a separate green active badge appears."
            ),
        ],
    )
    _add_section(
        _("Apple Music Player Apps"),
        [
            _(
                "On Linux, Cider (paid one-time desktop app at cider.sh) plays full Apple Music subscription tracks and syncs playback controls automatically via MPRIS."
            ),
            _(
                "Optional Apple Developer tokens enable authenticated catalog search inside Radio; adding a User Token also imports your private Apple Music library playlists (neither is needed for full playback in your browser or player app)."
            ),
        ],
    )
    _add_section(
        _("Spotify App & Account Integration"),
        [
            _(
                "Without signing in inside Radio: use your Spotify account in the free Spotify Desktop App or open.spotify.com — paste Spotify links into playlists and control playback via MPRIS/SMTC right away."
            ),
            _(
                "With Spotify sign-in in Settings: search Spotify inside Radio, browse your playlists & podcasts, and send playlist tracks to Spotify Queue (direct remote playback requires Spotify Premium and an open Spotify player)."
            ),
        ],
    )
    _add_section(
        _("Podcasts: Apple vs. Spotify"),
        [
            _(
                "Apple Podcasts & RSS podcasts: play directly inside Radio with no login or external app needed — full episodes, seek bar, and playlists work built-in (only paid Apple Podcasts subscriber channels open in the browser)."
            ),
            _(
                "Spotify Podcasts: play via the Spotify app or open.spotify.com just like Spotify music (with Spotify sign-in in Radio you can browse Saved Shows & Episodes and queue them on Spotify Premium)."
            ),
        ],
    )

    links_row = Gtk.FlowBox()
    links_row.set_selection_mode(Gtk.SelectionMode.NONE)
    links_row.set_column_spacing(6)
    links_row.set_row_spacing(6)
    links_row.set_homogeneous(False)
    for btn_label, url in (
        (_("Open Apple Music"), "https://music.apple.com"),
        ("Cider", "https://cider.sh"),
        (_("Open Spotify"), "https://open.spotify.com"),
        (_("Get Spotify App"), "https://www.spotify.com/download"),
    ):
        b = Gtk.Button(label=btn_label)
        b.add_css_class("erm-btn")
        b.set_focus_on_click(False)
        b.connect("clicked", lambda _b, u=url: _open_external_url(u))
        links_row.insert(b, -1)
    body.append(links_row)

    scroll.set_child(body)
    root.append(scroll)

    actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    actions.set_halign(Gtk.Align.END)
    if on_open_settings is not None:
        settings_btn = Gtk.Button(label=_("Music Services"))
        settings_btn.add_css_class("erm-btn")
        settings_btn.set_focus_on_click(False)

        def _open_set(_b: Gtk.Button) -> None:
            win.close()
            on_open_settings()

        settings_btn.connect("clicked", _open_set)
        actions.append(settings_btn)

    close_btn = Gtk.Button(label=_("Close"))
    close_btn.add_css_class("erm-btn")
    close_btn.set_focus_on_click(False)
    close_btn.connect("clicked", lambda _b: win.close())
    actions.append(close_btn)
    root.append(actions)

    win.set_child(root)
    win.present()
    return win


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

        open_am_btn = Gtk.Button(label=_("Open Apple Music"))
        open_am_btn.add_css_class("erm-btn")
        open_am_btn.set_focus_on_click(False)
        open_am_btn.connect("clicked", lambda _b: _open_external_url("https://music.apple.com"))
        hdr.append(open_am_btn)

        cider_btn = Gtk.Button(label="Cider")
        cider_btn.add_css_class("erm-btn")
        cider_btn.set_focus_on_click(False)
        cider_btn.set_tooltip_text(_("Get Cider (Apple Music desktop app)"))
        cider_btn.connect("clicked", lambda _b: _open_external_url("https://cider.sh"))
        hdr.append(cider_btn)

        open_sp_btn = Gtk.Button(label=_("Open Spotify"))
        open_sp_btn.add_css_class("erm-btn")
        open_sp_btn.set_focus_on_click(False)
        open_sp_btn.connect("clicked", lambda _b: _open_external_url("https://open.spotify.com"))
        hdr.append(open_sp_btn)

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

        # Service Registration Status strip
        status_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._reg_sp_lbl = Gtk.Label(label="")
        self._reg_sp_lbl.add_css_class("erm-chip")
        self._reg_sp_lbl.set_use_markup(False)
        status_strip.append(self._reg_sp_lbl)

        self._reg_am_lbl = Gtk.Label(label="")
        self._reg_am_lbl.add_css_class("erm-chip")
        self._reg_am_lbl.set_use_markup(False)
        status_strip.append(self._reg_am_lbl)

        self._reg_active_lbl = Gtk.Label(label="")
        self._reg_active_lbl.add_css_class("erm-chip")
        self._reg_active_lbl.set_use_markup(False)
        self._reg_active_lbl.set_visible(False)
        status_strip.append(self._reg_active_lbl)
        self.append(status_strip)

        how_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        how_card.add_css_class("erm-card")
        how_lbl = Gtk.Label(
            label=_(
                "Radio & Podcasts play directly inside this app. Apple Music, Spotify & Amazon Music are DRM-protected — Play opens them in your browser or desktop player (e.g. Cider for Apple Music or Spotify Desktop App), and media controls sync back here automatically."
            )
        )
        how_lbl.set_use_markup(False)
        how_lbl.set_wrap(True)
        how_lbl.set_xalign(0.0)
        how_lbl.add_css_class("erm-station-meta")
        how_card.append(how_lbl)

        guide_btn = Gtk.Button(label=_("Step-by-step guide"))
        guide_btn.add_css_class("erm-btn")
        guide_btn.set_focus_on_click(False)
        guide_btn.set_halign(Gtk.Align.START)
        guide_btn.connect(
            "clicked",
            lambda _b: show_remote_playback_guide_dialog(
                self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
                on_open_settings=self._on_open_settings,
            ),
        )
        how_card.append(guide_btn)
        self.append(how_card)
        self._refresh_registration_labels()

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
        prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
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

        next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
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
        self._amz_url_entry.set_placeholder_text("https://music.apple.com/... · open.spotify.com/... · music.amazon.com/...")
        self._amz_url_entry.set_hexpand(True)
        guard_text_field(self._amz_url_entry, max_length=1024)
        amz_row.append(self._amz_url_entry)

        self._amz_title_entry = Gtk.Entry()
        self._amz_title_entry.set_placeholder_text(_("Title (optional)"))
        self._amz_title_entry.set_size_request(160, -1)
        guard_text_field(self._amz_title_entry)
        amz_row.append(self._amz_title_entry)

        amz_add_btn = Gtk.Button(label=_("Add link"))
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
            self._refresh_registration_labels()
            return
        prov = _provider_label(str(info.get("provider") or "mpris"))
        state = _("Playing") if info.get("playing") else _("Paused")
        self._now_provider.set_text(f"{prov} · {state}")
        self._now_title.set_text(str(info.get("title") or ""))
        self._now_artist.set_text(str(info.get("artist") or info.get("album") or ""))
        self._now_play_btn.set_label("⏸" if info.get("playing") else "▶")
        self._refresh_registration_labels()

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
        if "://" in query or query.lower().startswith(("http:", "https:", "spotify:", "apple:")):
            self._status_lbl.set_text(_("Paste links in the link bar below, or enter a song/artist to search."))
            self._status_lbl.set_visible(True)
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
                apple_hits: list[StreamingItem] = []
                if self._apple.is_configured():
                    try:
                        apple_hits = self._apple.search_catalog(query, limit=10)
                    except Exception:
                        apple_hits = []
                if not apple_hits:
                    apple_hits = self._apple.search_public_itunes_tracks(query=query, limit=20)
                results.extend(apple_hits)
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
        item = (
            AppleMusicClient.item_from_url(url, title=title)
            or SpotifyClient.item_from_url(url, title=title)
            or AmazonMusicHelper.item_from_url(url, title=title)
        )
        if item is None:
            self._amz_err_lbl.set_text(
                _("Please enter a valid Apple Music, Spotify, or Amazon Music URL.")
            )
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

    def _refresh_registration_labels(self) -> None:
        if self._spotify.is_connected():
            self._reg_sp_lbl.set_text(f"● Spotify · {_('Connected · Remote control')}")
        else:
            self._reg_sp_lbl.set_text(f"● Spotify · {_('Links only · Not connected')}")
        am_data = self._apple._auth.get_apple_music() if hasattr(self._apple, "_auth") else {}
        if am_data.get("developer_token") and am_data.get("user_token"):
            self._reg_am_lbl.set_text(f"● Apple Music · {_('Connected · Private library')}")
        elif self._apple.is_configured():
            self._reg_am_lbl.set_text(f"● Apple Music · {_('Catalog API only')}")
        else:
            self._reg_am_lbl.set_text(f"● Apple Music · {_('Search ready · External player')}")
        active_prov = str((self._active_now or {}).get("provider") or "")
        if active_prov == "apple_music":
            self._reg_active_lbl.set_text(f"● {_('Apple Music active')}")
            self._reg_active_lbl.set_visible(True)
        elif active_prov == "spotify":
            self._reg_active_lbl.set_text(f"● {_('Spotify active')}")
            self._reg_active_lbl.set_visible(True)
        else:
            self._reg_active_lbl.set_visible(False)

    def rebuild(self) -> None:
        self._refresh_registration_labels()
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
                label=_(
                    "Search Apple Music songs above right away, paste any Apple Music, Spotify, or Amazon Music link, or connect Spotify in Settings."
                )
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
        title.set_use_markup(False)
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
        sub.set_use_markup(False)
        sub.add_css_class("erm-station-meta")
        sub.set_xalign(0.0)
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        meta.append(sub)
        row.append(meta)

        if self._spotify.is_connected() and item.provider == "spotify" and item.kind == "show":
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
            self._spotify.is_connected()
            and self._on_add_spotify_queue is not None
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
