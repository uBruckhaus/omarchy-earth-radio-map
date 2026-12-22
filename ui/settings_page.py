"""Settings page with responsive left navigation sidebar (wide) and top strip (small view)."""

from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk

from radio.streaming import _open_external_url

from radio.ask_ai import (
    FAVORITES_CONSENT_HINT,
    SERVER_FAVORITES_NOTE,
    AskRunner,
    can_share_favorites,
    destination,
    favorites_consent_text,
    forwarding_warning,
    helper_tag,
    selectable_helpers,
)
from radio.i18n import SUPPORTED_LANGUAGES, _, language_name, system_language
from radio.map_skins import MAP_SKINS
from radio.translation_models import (
    TRANSLATION_MODEL_CATALOG,
    TranslationAdvisorAction,
    TranslationAdvisorAnswer,
    TranslationModelPullProgress,
    TranslationModelSpec,
    build_translation_advisor_prompt,
    parse_translation_advisor_answer,
    pull_ollama_translation_model,
    search_translation_models,
)
from .input_guard import guard_text_field

SETTINGS_COMPACT_WIDTH = 700


def _ai_mode_from_setting(val: Any) -> str:
    if val is True:
        return "on"
    if val is False:
        return "off"
    return "auto"


def _setting_from_ai_mode(mode: str) -> bool | None:
    if mode == "on":
        return True
    if mode == "off":
        return False
    return None


class SettingsPage(Gtk.Box):
    def __init__(
        self,
        *,
        settings: dict[str, Any],
        on_back: Callable[[], None],
        on_change: Callable[[str, Any], None],
        on_refresh_catalog: Callable[[], None],
        on_sync_maprisma: Callable[[], None] | None = None,
        on_refresh_ai_helpers: Callable[[], None] | None = None,
        guides_section: Gtk.Widget | None = None,
        streaming_auth: Any = None,
        on_spotify_connect: Callable[[str], None] | None = None,
        on_spotify_disconnect: Callable[[], None] | None = None,
        on_apple_tokens_saved: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_margin_top(14)
        self.set_margin_bottom(16)
        self.set_margin_start(16)
        self.set_margin_end(16)

        self._on_back = on_back
        self._on_change = on_change
        self._on_refresh_catalog = on_refresh_catalog
        self._on_refresh_ai_helpers = on_refresh_ai_helpers
        self._streaming_auth = streaming_auth
        self._on_spotify_connect = on_spotify_connect
        self._on_spotify_disconnect = on_spotify_disconnect
        self._on_apple_tokens_saved = on_apple_tokens_saved
        self._ready = False
        self._compact = False
        self._selected_category = "window"
        self._ai_helper_ids: list[str] = [""]
        self._ai_helper_sig: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._ai_ready_helpers: list[dict[str, Any]] = []
        self._active_helper: dict[str, Any] | None = None
        self._ai_helpers_loading = False
        self._pending_ai_refresh = False
        self._installed_ollama_map: dict[str, str] = {}
        self._session_installed_models: set[str] = set()
        self._trans_model_results: list[TranslationModelSpec] = list(TRANSLATION_MODEL_CATALOG)
        self._trans_search_seq = 0
        self._trans_search_in_flight = False
        self._installing_model_id: str | None = None
        self._install_cancel: threading.Event | None = None
        self._progress_lock = threading.Lock()
        self._latest_progress: tuple[str, TranslationModelPullProgress] | None = None
        self._progress_idle_pending = False
        self._trans_ask_runner = AskRunner()
        self._trans_ask_seq = 0
        self._trans_ask_busy = False
        self._trans_ask_running = False
        self._trans_ask_cancelling = False
        self._trans_ask_open = False
        self._trans_ask_thread: threading.Thread | None = None
        self._ai_enabled_setting: Any = settings.get("ai_enabled")
        self._ai_typed_only: bool = bool(settings.get("ai_typed_only"))
        self._settings_lang = str(settings.get("language") or "auto")

        # Header row: [← Back · ⌫]  SETTINGS
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        back_btn = Gtk.Button(label=f"← {_('Back')} · ⌫")
        back_btn.add_css_class("erm-btn")
        back_btn.set_tooltip_text(_("Back (Backspace, Esc)"))
        back_btn.connect("clicked", lambda _b: self._on_back())
        hdr.append(back_btn)

        title = Gtk.Label(label=_("SETTINGS"))
        title.add_css_class("erm-section-title")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        hdr.append(title)
        self.append(hdr)

        categories: list[tuple[str, str]] = [
            ("window", _("Window & Interface")),
            ("map", _("Map & 3D Atlas")),
            ("radio", _("Radio & Guides")),
            ("music", _("Music Services")),
            ("ai", _("AI & Models")),
        ]

        # Compact horizontal category bar (shown in small / narrow view)
        self._compact_nav_scroll = Gtk.ScrolledWindow()
        self._compact_nav_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._compact_nav_scroll.set_vexpand(False)
        self._compact_nav_scroll.set_visible(False)
        compact_nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._compact_nav_buttons: dict[str, Gtk.Button] = {}
        for cid, label in categories:
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, cat=cid: self.select_category(cat))
            compact_nav_box.append(btn)
            self._compact_nav_buttons[cid] = btn
        self._compact_nav_scroll.set_child(compact_nav_box)
        self.append(self._compact_nav_scroll)

        # Main split body: Left navigation sidebar + Right scrollable category content
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        body.set_vexpand(True)
        body.set_hexpand(True)

        self._sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._sidebar.add_css_class("erm-card")
        self._sidebar.set_size_request(196, -1)
        self._sidebar.set_valign(Gtk.Align.START)
        self._sidebar_buttons: dict[str, Gtk.Button] = {}
        for cid, label in categories:
            btn = Gtk.Button()
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(0.0)
            btn.set_child(lbl)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, cat=cid: self.select_category(cat))
            self._sidebar.append(btn)
            self._sidebar_buttons[cid] = btn
        body.append(self._sidebar)

        self._content_scroll = Gtk.ScrolledWindow()
        self._content_scroll.set_vexpand(True)
        self._content_scroll.set_hexpand(True)
        self._content_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._stack.set_vhomogeneous(False)
        self._stack.set_hhomogeneous(False)

        # Category 1: App & Player
        page_win = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card_app = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_app.add_css_class("erm-card")
        card_app.append(self._heading(_("App")))

        lang_ids = ["auto"] + [c for c, _n in SUPPORTED_LANGUAGES]
        lang_labels = [_("System ({0})").format(language_name(system_language()))] + [
            n for _c, n in SUPPORTED_LANGUAGES
        ]
        self._lang_dd = self._dropdown(lang_ids, lang_labels, settings.get("language", "auto"), "language")
        card_app.append(self._row(_("Language"), self._lang_dd, _("Interface language (restarts window)")))

        app_ids = ["system", "dark", "light"]
        app_labels = [_("Follow the desktop"), _("Dark"), _("Light")]
        self._app_dd = self._dropdown(app_ids, app_labels, settings.get("appearance", "system"), "appearance")
        card_app.append(self._row(_("Appearance"), self._app_dd, _("Color scheme")))

        app_skin_ids = ["native", "synthwave", "cozy", "terminal", "disco", "zen"]
        app_skin_labels = [_("Native"), _("Synthwave"), _("Cozy"), _("Terminal"), _("Disco"), _("Zen")]
        self._app_skin_dd = self._dropdown(
            app_skin_ids,
            app_skin_labels,
            settings.get("app_skin", "native"),
            "app_skin",
        )
        card_app.append(self._row(_("App skin"), self._app_skin_dd, _("Per-app color skin overriding the desktop theme")))

        cor_ids = ["windows", "rounded", "slight", "square"]
        cor_labels = [_("Follow the desktop"), _("Rounded"), _("Slightly rounded"), _("Square")]
        self._cor_dd = self._dropdown(cor_ids, cor_labels, settings.get("corners", "windows"), "corners")
        card_app.append(self._row(_("Corners"), self._cor_dd, _("Button and panel corner rounding")))

        self._shot_sw = self._switch(bool(settings.get("screenshots", True)), "screenshots")
        card_app.append(
            self._row(
                _("F12 screenshots"),
                self._shot_sw,
                _("Save screenshots of the window to ~/Pictures/Earth Radio Map"),
            )
        )
        page_win.append(card_app)

        card_player = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_player.add_css_class("erm-card")
        card_player.append(self._heading(_("Player")))

        dv_ids = ["full", "widget", "small"]
        dv_labels = [_("Full app"), _("Widget player"), _("Small view")]
        dv_initial = str(settings.get("default_view") or "")
        if dv_initial not in dv_ids:
            dv_initial = "small" if bool(settings.get("start_small_view", False)) else "full"
        self._default_view_dd = self._dropdown(dv_ids, dv_labels, dv_initial, "default_view")
        card_player.append(
            self._row(
                _("Default view"),
                self._default_view_dd,
                _("Choose whether to open the full workspace, the compact Widget player, or the mini-player"),
            )
        )

        self._small_view_sw = self._switch(bool(settings.get("start_small_view", False)), "start_small_view")
        card_player.append(
            self._row(
                _("Start in small view"),
                self._small_view_sw,
                _("Open as a compact mini-player without the map, view tabs, or genre bar"),
            )
        )
        self._widget_anim_sw = self._switch(bool(settings.get("widget_animations", True)), "widget_animations")
        card_player.append(
            self._row(
                _("Widget animations"),
                self._widget_anim_sw,
                _("Enable subtle pulse, equalizer, and transition animations in the Widget player"),
            )
        )

        wskin_ids = ["follow", "native", "synthwave", "cozy", "terminal", "disco", "zen"]
        wskin_labels = [
            _("Follow app skin"),
            _("Native"),
            _("Synthwave"),
            _("Cozy"),
            _("Terminal"),
            _("Disco"),
            _("Zen"),
        ]
        self._widget_skin_dd = self._dropdown(
            wskin_ids,
            wskin_labels,
            str(settings.get("widget_skin", "follow")),
            "widget_skin",
        )
        card_player.append(
            self._row(
                _("Player skin"),
                self._widget_skin_dd,
                _("Choose a separate colorful skin for the Widget player and mini-player"),
            )
        )

        wcor_ids = ["follow", "pill", "rounded", "slight", "square"]
        wcor_labels = [
            _("Follow app corners"),
            _("Extra rounded"),
            _("Rounded"),
            _("Slightly rounded"),
            _("Square"),
        ]
        self._widget_cor_dd = self._dropdown(
            wcor_ids,
            wcor_labels,
            str(settings.get("widget_corners", "follow")),
            "widget_corners",
        )
        card_player.append(
            self._row(
                _("Player corners"),
                self._widget_cor_dd,
                _("Choose separate corner rounding for the Widget player and mini-player"),
            )
        )

        wbg_ids = [
            "none",
            "aurora",
            "mesh",
            "synthwave_grid",
            "crt_wave",
            "rain",
            "vinyl_waves",
            "confetti_bubbles",
            "starfield_warp",
            "prism_bars",
        ]
        wbg_labels = [
            _("None"),
            _("Aurora"),
            _("Mesh"),
            _("Synthwave grid"),
            _("CRT wave"),
            _("Rain"),
            _("Vinyl waves"),
            _("Pop Bubbles"),
            _("Cosmic Stars"),
            _("Party Equalizer"),
        ]
        self._widget_bg_dd = self._dropdown(
            wbg_ids,
            wbg_labels,
            str(settings.get("widget_background", "none")),
            "widget_background",
        )
        card_player.append(
            self._row(
                _("Widget background"),
                self._widget_bg_dd,
                _("Colorful animated background behind the Widget player"),
            )
        )

        wbc_ids = ["rainbow", "neon_pop", "sunset", "ocean", "candy", "cyber", "theme"]
        wbc_labels = [
            _("Rainbow Pop"),
            _("Neon Pop"),
            _("Sunset Glow"),
            _("Ocean Wave"),
            _("Cotton Candy"),
            _("Cyber Lime"),
            _("Follow theme"),
        ]
        self._widget_bg_color_dd = self._dropdown(
            wbc_ids,
            wbc_labels,
            str(settings.get("widget_background_color", "rainbow")),
            "widget_background_color",
        )
        card_player.append(
            self._row(
                _("Background colors"),
                self._widget_bg_color_dd,
                _("Pick a fun color palette for the animated player background"),
            )
        )
        page_win.append(card_player)
        self._stack.add_named(page_win, "window")

        # Category 2: Main Map
        page_map = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card_map = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_map.add_css_class("erm-card")
        card_map.append(self._heading(_("Main Map")))

        self._hide_map_sw = self._switch(bool(settings.get("hide_map", False)), "hide_map")
        card_map.append(
            self._row(
                _("Hide map column"),
                self._hide_map_sw,
                _("Hide the center map and 3D globe column and show Favorites and Stations side by side"),
            )
        )

        self._skin_ids = ["auto"] + [s.id for s in MAP_SKINS]
        skin_labels = [_("Automatic (follows theme)")] + [_(s.label_key) for s in MAP_SKINS]
        self._skin_dd = self._dropdown(self._skin_ids, skin_labels, settings.get("skin", "auto"), "skin")
        card_map.append(self._row(_("Map skin"), self._skin_dd, _("Default OpenStreetMap & Atlas skin")))

        self._borders_sw = self._switch(bool(settings.get("show_borders", True)), "show_borders")
        card_map.append(
            self._row(
                _("Country borders overlay"),
                self._borders_sw,
                _("Draw crisp Natural Earth country borders over every map skin"),
            )
        )

        self._rot_sw = self._switch(bool(settings.get("auto_rotate", True)), "auto_rotate")
        card_map.append(
            self._row(
                _("Atlas idle auto-rotation"),
                self._rot_sw,
                _("Slowly spin the 3D Earth Atlas when idle"),
            )
        )

        self._day_night_sw = self._switch(bool(settings.get("day_night", True)), "day_night")
        card_map.append(
            self._row(
                _("Live Day/Night terminator"),
                self._day_night_sw,
                _("Shade the 3D Earth Atlas using the real-time UTC sun position"),
            )
        )
        page_map.append(card_map)
        self._stack.add_named(page_map, "map")

        # Category 3: Radio Directory, Sync & Programme Guides
        page_radio = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card_dir = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_dir.add_css_class("erm-card")
        card_dir.append(self._heading(_("Radio")))

        dir_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._catalog_lbl = Gtk.Label(label="")
        self._catalog_lbl.add_css_class("erm-station-meta")
        self._catalog_lbl.set_xalign(0.0)
        self._catalog_lbl.set_hexpand(True)
        dir_row.append(self._catalog_lbl)

        self._refresh_btn = Gtk.Button(label=_("Refresh now"))
        self._refresh_btn.add_css_class("erm-btn")
        self._refresh_btn.connect("clicked", lambda _b: self._on_refresh_catalog())
        dir_row.append(self._refresh_btn)
        card_dir.append(dir_row)

        if on_sync_maprisma is not None:
            sync_btn = Gtk.Button(label=_("Import favorites from Maprisma Radio"))
            sync_btn.add_css_class("erm-btn")
            sync_btn.connect("clicked", lambda _b: on_sync_maprisma())
            card_dir.append(
                self._row(
                    _("Shared Favorites"),
                    sync_btn,
                    _("Import saved favorites from Maprisma Radio without duplicating existing entries"),
                )
            )

        note = Gtk.Label(
            label=_(
                "Stations are fetched from the public Radio Browser directory and cached locally for 24 hours. "
                "Map tiles come from OpenStreetMap, Esri (Canvas and World Imagery), and OpenTopoMap, "
                "all without an API key."
            )
        )
        note.add_css_class("erm-station-meta")
        note.set_wrap(True)
        note.set_xalign(0.0)
        card_dir.append(note)
        page_radio.append(card_dir)

        if guides_section is not None:
            page_radio.append(guides_section)
        self._stack.add_named(page_radio, "radio")

        # Category 4: AI & Local Translation Models
        page_ai = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card_ai = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_ai.add_css_class("erm-card")
        card_ai.append(self._heading(_("AI")))

        self._ai_mode_ids = ["auto", "on", "off"]
        ai_mode_labels = [_("Automatic"), _("Always on"), _("Off")]
        self._ai_mode_dd = Gtk.DropDown.new_from_strings(ai_mode_labels)
        cur_mode = _ai_mode_from_setting(settings.get("ai_enabled"))
        self._ai_mode_dd.set_selected(self._ai_mode_ids.index(cur_mode))
        self._ai_mode_dd.connect(
            "notify::selected",
            lambda d, _p: self._emit("ai_enabled", _setting_from_ai_mode(self._ai_mode_ids[d.get_selected()]))
            if 0 <= d.get_selected() < len(self._ai_mode_ids)
            else None,
        )
        card_ai.append(
            self._row(
                _("Ask AI"),
                self._ai_mode_dd,
                _("Automatic turns Ask AI on whenever a signed-in AI agent or a model server is ready"),
            )
        )

        helper_ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._ai_helper_dd = Gtk.DropDown.new_from_strings([_("Automatic")])
        self._ai_helper_dd.set_selected(0)
        self._ai_helper_dd.connect("notify::selected", self._on_ai_helper_selected)
        helper_ctrl.append(self._ai_helper_dd)

        self._ai_refresh_btn = Gtk.Button(label="↻")
        self._ai_refresh_btn.add_css_class("erm-icon-btn")
        self._ai_refresh_btn.set_focus_on_click(False)
        self._ai_refresh_btn.set_tooltip_text(_("Rescan installed AI agents and model servers"))
        self._ai_refresh_btn.connect(
            "clicked",
            lambda _b: self._on_refresh_ai_helpers() if self._on_refresh_ai_helpers is not None else None,
        )
        helper_ctrl.append(self._ai_refresh_btn)
        card_ai.append(
            self._row(
                _("AI helper"),
                helper_ctrl,
                _("Installed AI coding agent or model server used for Ask AI"),
            )
        )

        self._ai_dest_lbl = Gtk.Label(label="")
        self._ai_dest_lbl.set_use_markup(False)
        self._ai_dest_lbl.add_css_class("erm-station-meta")
        self._ai_dest_lbl.set_wrap(True)
        self._ai_dest_lbl.set_xalign(0.0)
        self._ai_dest_lbl.set_visible(False)
        card_ai.append(self._ai_dest_lbl)

        self._ai_token_hint_sw = self._switch(settings.get("ai_token_hint") is not False, "ai_token_hint")
        card_ai.append(
            self._row(
                _("Show token usage hint"),
                self._ai_token_hint_sw,
                _("Show a reminder in Ask AI when an AI agent's tokens or plan limits are used (where a question goes is always shown)"),
            )
        )

        self._ai_typed_only_sw = self._switch(bool(settings.get("ai_typed_only", False)), "ai_typed_only")
        card_ai.append(
            self._row(
                _("Only send what I typed"),
                self._ai_typed_only_sw,
                _("Limit Ask AI requests to the text you type — no playing station, recent songs, or station list"),
            )
        )

        self._ai_share_fav_sw = Gtk.Switch()
        self._ai_share_fav_sw.set_active(False)
        self._ai_share_fav_sw.set_sensitive(False)
        self._ai_share_fav_sw.set_valign(Gtk.Align.CENTER)
        self._ai_share_fav_sw.connect("state-set", self._on_ai_share_fav_state_set)
        card_ai.append(
            self._row(
                _("Include saved favorites in Ask AI"),
                self._ai_share_fav_sw,
                _(FAVORITES_CONSENT_HINT),
            )
        )

        self._ai_fav_confirm_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._ai_fav_confirm_box.add_css_class("erm-ask-card-accent")
        self._ai_fav_confirm_box.set_visible(False)
        self._ai_fav_confirm_title = Gtk.Label(label=_("Include saved favorites in Ask AI?"))
        self._ai_fav_confirm_title.set_use_markup(False)
        self._ai_fav_confirm_title.add_css_class("erm-station-name")
        self._ai_fav_confirm_title.set_xalign(0.0)
        self._ai_fav_confirm_title.set_wrap(True)
        self._ai_fav_confirm_box.append(self._ai_fav_confirm_title)
        self._ai_fav_confirm_body = Gtk.Label(
            label=_(
                "This sends your saved favorite station names (including custom nicknames) with "
                "Programme & schedule AI prompts. Without this, saved favorites are not sent."
            )
        )
        self._ai_fav_confirm_body.set_use_markup(False)
        self._ai_fav_confirm_body.add_css_class("erm-station-meta")
        self._ai_fav_confirm_body.set_xalign(0.0)
        self._ai_fav_confirm_body.set_wrap(True)
        self._ai_fav_confirm_box.append(self._ai_fav_confirm_body)
        fav_c_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        fav_c_cancel = Gtk.Button(label=_("Cancel"))
        fav_c_cancel.add_css_class("erm-btn")
        fav_c_cancel.set_focus_on_click(False)
        fav_c_cancel.connect("clicked", lambda _b: self._cancel_ai_share_fav())
        fav_c_btns.append(fav_c_cancel)
        fav_c_accept = Gtk.Button(label=_("Include favorites"))
        fav_c_accept.add_css_class("erm-btn")
        fav_c_accept.add_css_class("accent")
        fav_c_accept.set_focus_on_click(False)
        fav_c_accept.connect("clicked", lambda _b: self._accept_ai_share_fav())
        fav_c_btns.append(fav_c_accept)
        self._ai_fav_confirm_box.append(fav_c_btns)
        card_ai.append(self._ai_fav_confirm_box)

        self._ai_status_lbl = Gtk.Label(label="")
        self._ai_status_lbl.set_use_markup(False)
        self._ai_status_lbl.add_css_class("erm-station-meta")
        self._ai_status_lbl.set_wrap(True)
        self._ai_status_lbl.set_xalign(0.0)
        card_ai.append(self._ai_status_lbl)
        page_ai.append(card_ai)

        # Card 4b: Search & install local translation model (Ollama / Hugging Face GGUF)
        card_models = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_models.add_css_class("erm-card")
        card_models.append(self._heading(_("Local Translation Models")))

        trans_title = Gtk.Label(
            label=_("Search & install local translation model (Ollama / Hugging Face GGUF)")
        )
        trans_title.set_use_markup(False)
        trans_title.add_css_class("erm-station-meta")
        trans_title.set_xalign(0.0)
        trans_title.set_wrap(True)
        card_models.append(trans_title)

        trans_search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._trans_search_entry = Gtk.Entry()
        self._trans_search_entry.set_hexpand(True)
        self._trans_search_entry.set_max_length(128)
        self._trans_search_entry.set_placeholder_text(
            _("Filter local models or enter an Ollama / hf.co tag…")
        )
        guard_text_field(self._trans_search_entry)
        self._trans_search_entry.connect("activate", lambda _e: self._on_search_trans_models(online=False))
        self._trans_search_entry.connect("changed", self._on_trans_search_changed)
        trans_search_row.append(self._trans_search_entry)

        self._trans_search_btn = Gtk.Button(label=_("Search Hugging Face"))
        self._trans_search_btn.add_css_class("erm-btn")
        self._trans_search_btn.set_focus_on_click(False)
        self._trans_search_btn.set_tooltip_text(_("Send query to huggingface.co to find GGUF models"))
        self._trans_search_btn.connect("clicked", lambda _b: self._on_search_trans_models(online=True))
        trans_search_row.append(self._trans_search_btn)

        self._trans_ask_btn = Gtk.Button(label=_("Ask AI"))
        self._trans_ask_btn.add_css_class("erm-btn")
        self._trans_ask_btn.set_focus_on_click(False)
        self._trans_ask_btn.set_visible(False)
        self._trans_ask_btn.set_tooltip_text(_("Ask your installed AI helper to recommend and install a translation model"))
        self._trans_ask_btn.connect("clicked", lambda _b: self._toggle_trans_ask())
        trans_search_row.append(self._trans_ask_btn)
        card_models.append(trans_search_row)

        # Inline Ask AI model advisor (shown only when an AI helper is ready and user opens it)
        self._trans_ask_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._trans_ask_box.set_visible(False)

        self._trans_ask_dest_lbl = Gtk.Label(label="")
        self._trans_ask_dest_lbl.set_use_markup(False)
        self._trans_ask_dest_lbl.add_css_class("erm-station-meta")
        self._trans_ask_dest_lbl.set_wrap(True)
        self._trans_ask_dest_lbl.set_xalign(0.0)
        self._trans_ask_box.append(self._trans_ask_dest_lbl)

        ask_input_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._trans_ask_entry = Gtk.Entry()
        self._trans_ask_entry.set_hexpand(True)
        self._trans_ask_entry.set_max_length(240)
        self._trans_ask_entry.set_placeholder_text(_("Ask for faster, smaller, or language-specific models…"))
        guard_text_field(self._trans_ask_entry)
        self._trans_ask_entry.connect("activate", lambda _e: self._on_submit_trans_ask())
        ask_input_row.append(self._trans_ask_entry)

        self._trans_ask_submit_btn = Gtk.Button(label=_("Ask"))
        self._trans_ask_submit_btn.add_css_class("erm-btn")
        self._trans_ask_submit_btn.set_focus_on_click(False)
        self._trans_ask_submit_btn.connect("clicked", lambda _b: self._on_submit_trans_ask())
        ask_input_row.append(self._trans_ask_submit_btn)

        self._trans_ask_cancel_btn = Gtk.Button(label=_("Cancel"))
        self._trans_ask_cancel_btn.add_css_class("erm-btn")
        self._trans_ask_cancel_btn.set_focus_on_click(False)
        self._trans_ask_cancel_btn.set_visible(False)
        self._trans_ask_cancel_btn.connect("clicked", lambda _b: self._on_cancel_trans_ask())
        ask_input_row.append(self._trans_ask_cancel_btn)
        self._trans_ask_box.append(ask_input_row)

        self._trans_ask_answer_lbl = Gtk.Label(label="")
        self._trans_ask_answer_lbl.set_use_markup(False)
        self._trans_ask_answer_lbl.set_wrap(True)
        self._trans_ask_answer_lbl.set_selectable(True)
        self._trans_ask_answer_lbl.set_xalign(0.0)
        self._trans_ask_answer_lbl.set_visible(False)
        self._trans_ask_box.append(self._trans_ask_answer_lbl)

        self._trans_ask_actions_flow = Gtk.FlowBox()
        self._trans_ask_actions_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._trans_ask_actions_flow.set_row_spacing(6)
        self._trans_ask_actions_flow.set_column_spacing(8)
        self._trans_ask_actions_flow.set_homogeneous(False)
        self._trans_ask_actions_flow.set_visible(False)
        self._trans_ask_box.append(self._trans_ask_actions_flow)
        card_models.append(self._trans_ask_box)

        self._trans_models_flow = Gtk.FlowBox()
        self._trans_models_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._trans_models_flow.set_row_spacing(6)
        self._trans_models_flow.set_column_spacing(8)
        self._trans_models_flow.set_homogeneous(False)
        card_models.append(self._trans_models_flow)

        self._trans_progress_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._trans_progress_row.set_visible(False)
        progress_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        progress_col.set_hexpand(True)
        self._trans_progress_lbl = Gtk.Label(label="")
        self._trans_progress_lbl.set_use_markup(False)
        self._trans_progress_lbl.add_css_class("erm-station-meta")
        self._trans_progress_lbl.set_xalign(0.0)
        self._trans_progress_lbl.set_ellipsize(2)  # Pango.EllipsizeMode.END
        progress_col.append(self._trans_progress_lbl)
        self._trans_progress_bar = Gtk.ProgressBar()
        progress_col.append(self._trans_progress_bar)
        self._trans_progress_row.append(progress_col)
        self._trans_cancel_btn = Gtk.Button(label=_("Cancel"))
        self._trans_cancel_btn.add_css_class("erm-btn")
        self._trans_cancel_btn.set_focus_on_click(False)
        self._trans_cancel_btn.connect("clicked", lambda _b: self._cancel_trans_install())
        self._trans_progress_row.append(self._trans_cancel_btn)
        card_models.append(self._trans_progress_row)

        self._trans_error_lbl = Gtk.Label(label="")
        self._trans_error_lbl.set_use_markup(False)
        self._trans_error_lbl.add_css_class("erm-station-meta")
        self._trans_error_lbl.set_wrap(True)
        self._trans_error_lbl.set_xalign(0.0)
        self._trans_error_lbl.set_visible(False)
        card_models.append(self._trans_error_lbl)

        self._rebuild_trans_model_chips()
        page_ai.append(card_models)
        self._stack.add_named(page_ai, "ai")

        # Category: Music Services (Spotify PKCE, Apple Music, Amazon Music, MPRIS)
        page_music = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

        guide_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        guide_card.add_css_class("erm-card")
        guide_meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        guide_meta.set_hexpand(True)
        guide_title = Gtk.Label(label=_("How to use browser & remote player apps"))
        guide_title.set_use_markup(False)
        guide_title.set_xalign(0.0)
        guide_title.set_wrap(True)
        guide_title.add_css_class("erm-station-name")
        guide_meta.append(guide_title)
        guide_sub = Gtk.Label(
            label=_(
                "Step-by-step guide for playing Apple Music, Spotify & Amazon Music playlist titles."
            )
        )
        guide_sub.set_use_markup(False)
        guide_sub.set_xalign(0.0)
        guide_sub.set_wrap(True)
        guide_sub.add_css_class("erm-station-meta")
        guide_meta.append(guide_sub)
        guide_card.append(guide_meta)

        def _open_music_guide(_b: Gtk.Button) -> None:
            from .streaming_view import show_remote_playback_guide_dialog

            root = self.get_root()
            show_remote_playback_guide_dialog(root if isinstance(root, Gtk.Window) else None)

        open_guide_btn = Gtk.Button(label=_("Open guide"))
        open_guide_btn.add_css_class("erm-btn")
        open_guide_btn.set_valign(Gtk.Align.CENTER)
        open_guide_btn.connect("clicked", _open_music_guide)
        guide_card.append(open_guide_btn)
        page_music.append(guide_card)

        sp_data = streaming_auth.get_spotify() if streaming_auth is not None else {}
        am_data = streaming_auth.get_apple_music() if streaming_auth is not None else {}

        card_am = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_am.add_css_class("erm-card")
        am_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        am_title = self._heading("Apple Music")
        am_title.set_hexpand(True)
        am_hdr.append(am_title)
        self._am_status_lbl = Gtk.Label(
            label=_("Connected · Private library")
            if (am_data.get("developer_token") and am_data.get("user_token"))
            else (
                _("Catalog API only")
                if am_data.get("developer_token")
                else _("Search ready · External player")
            )
        )
        self._am_status_lbl.set_use_markup(False)
        self._am_status_lbl.add_css_class("erm-station-meta")
        am_hdr.append(self._am_status_lbl)
        card_am.append(am_hdr)

        am_desc = Gtk.Label(
            label=_(
                "Search Apple Music songs and build AI playlists immediately — no login inside this app is required. Because Apple DRM-protects streams, clicking Play opens full songs in your signed-in browser or a desktop player app (browser sign-in is private and does not change the badge above)."
            )
        )
        am_desc.set_use_markup(False)
        am_desc.add_css_class("erm-station-meta")
        am_desc.set_xalign(0.0)
        am_desc.set_wrap(True)
        card_am.append(am_desc)

        am_web_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        am_open_btn = Gtk.Button(label=_("Open Apple Music in browser"))
        am_open_btn.add_css_class("erm-btn")
        am_open_btn.connect("clicked", lambda _b: _open_external_url("https://music.apple.com"))
        am_web_row.append(am_open_btn)

        am_cider_btn = Gtk.Button(label=_("Get Cider (Apple Music player)"))
        am_cider_btn.add_css_class("erm-btn")
        am_cider_btn.connect("clicked", lambda _b: _open_external_url("https://cider.sh"))
        am_web_row.append(am_cider_btn)
        card_am.append(am_web_row)

        am_tip = Gtk.Label(
            label=_(
                "Best experience on Linux: use Cider (paid desktop Apple Music client with full subscription playback and MPRIS controls) or stay signed in at music.apple.com in your browser."
            )
        )
        am_tip.set_use_markup(False)
        am_tip.add_css_class("erm-dim")
        am_tip.set_xalign(0.0)
        am_tip.set_wrap(True)
        card_am.append(am_tip)

        am_exp = Gtk.Expander(label=_("Advanced: Personal library tokens (optional)"))
        am_exp.set_expanded(bool(am_data.get("developer_token")))
        am_adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        am_adv_box.set_margin_top(6)

        am_adv_note = Gtk.Label(
            label=_("Only needed if you have an Apple Developer token to load private playlists.")
        )
        am_adv_note.add_css_class("erm-dim")
        am_adv_note.set_xalign(0.0)
        am_adv_note.set_wrap(True)
        am_adv_box.append(am_adv_note)

        self._am_dev_entry = Gtk.Entry()
        self._am_dev_entry.set_visibility(False)
        self._am_dev_entry.set_placeholder_text(_("Developer Token (JWT)"))
        self._am_dev_entry.set_text(str(am_data.get("developer_token") or ""))
        self._am_dev_entry.set_hexpand(True)
        guard_text_field(self._am_dev_entry, max_length=2048)
        am_adv_box.append(
            self._row(
                _("Developer Token"),
                self._am_dev_entry,
                _("Optional advanced setup: Apple MusicKit Developer JWT (ES256)"),
            )
        )

        self._am_user_entry = Gtk.Entry()
        self._am_user_entry.set_visibility(False)
        self._am_user_entry.set_placeholder_text(_("Music User Token"))
        self._am_user_entry.set_text(str(am_data.get("user_token") or ""))
        self._am_user_entry.set_hexpand(True)
        guard_text_field(self._am_user_entry, max_length=2048)
        am_adv_box.append(
            self._row(
                _("User Token"),
                self._am_user_entry,
                _("Optional Apple Music User Token for library playlists"),
            )
        )

        am_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        am_save_btn = Gtk.Button(label=_("Save Tokens"))
        am_save_btn.add_css_class("erm-btn")
        am_save_btn.connect(
            "clicked",
            lambda _b: self._on_apple_tokens_saved(
                self._am_dev_entry.get_text().strip(),
                self._am_user_entry.get_text().strip(),
            )
            if self._on_apple_tokens_saved is not None
            else None,
        )
        am_btn_row.append(am_save_btn)

        am_clear_btn = Gtk.Button(label=_("Clear"))
        am_clear_btn.add_css_class("erm-btn")
        am_clear_btn.connect("clicked", self._on_clear_apple_tokens)
        am_btn_row.append(am_clear_btn)
        am_adv_box.append(am_btn_row)
        am_exp.set_child(am_adv_box)
        card_am.append(am_exp)
        page_music.append(card_am)

        card_sp = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_sp.add_css_class("erm-card")
        sp_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sp_title = self._heading("Spotify")
        sp_title.set_hexpand(True)
        sp_hdr.append(sp_title)
        sp_connected = bool(
            sp_data.get("client_id")
            and (sp_data.get("access_token") or sp_data.get("refresh_token"))
        )
        self._sp_status_lbl = Gtk.Label(
            label=_("Connected · Remote control")
            if sp_connected
            else _("Links only · Not connected")
        )
        self._sp_status_lbl.set_use_markup(False)
        self._sp_status_lbl.add_css_class("erm-station-meta")
        sp_hdr.append(self._sp_status_lbl)
        card_sp.append(sp_hdr)

        sp_desc = Gtk.Label(
            label=_(
                "Without sign-in: paste Spotify links and control the Spotify desktop app or browser automatically. With sign-in below: search Spotify, browse your playlists & podcasts, build AI playlists, and send tracks to Spotify Queue (direct playback control requires Spotify Premium and an open Spotify player)."
            )
        )
        sp_desc.set_use_markup(False)
        sp_desc.add_css_class("erm-station-meta")
        sp_desc.set_xalign(0.0)
        sp_desc.set_wrap(True)
        card_sp.append(sp_desc)

        sp_links_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sp_web_btn = Gtk.Button(label=_("Open Spotify in browser"))
        sp_web_btn.add_css_class("erm-btn")
        sp_web_btn.connect("clicked", lambda _b: _open_external_url("https://open.spotify.com"))
        sp_links_row.append(sp_web_btn)

        sp_app_btn = Gtk.Button(label=_("Get Spotify Desktop App"))
        sp_app_btn.add_css_class("erm-btn")
        sp_app_btn.connect("clicked", lambda _b: _open_external_url("https://www.spotify.com/download"))
        sp_links_row.append(sp_app_btn)
        card_sp.append(sp_links_row)

        sp_exp = Gtk.Expander(label=_("Connect Spotify account (advanced setup)"))
        sp_exp.set_expanded(
            bool(sp_data.get("access_token") or sp_data.get("refresh_token") or sp_data.get("client_id"))
        )
        sp_adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sp_adv_box.set_margin_top(6)

        sp_prem = Gtk.Label(
            label=_("Direct playback control requires Spotify Premium and a free Spotify Dashboard app.")
        )
        sp_prem.add_css_class("erm-dim")
        sp_prem.set_xalign(0.0)
        sp_prem.set_wrap(True)
        sp_adv_box.append(sp_prem)

        sp_dash_btn = Gtk.Button(label=_("Open Spotify Dashboard"))
        sp_dash_btn.add_css_class("erm-btn")
        sp_dash_btn.set_halign(Gtk.Align.START)
        sp_dash_btn.connect(
            "clicked", lambda _b: _open_external_url("https://developer.spotify.com/dashboard")
        )
        sp_adv_box.append(sp_dash_btn)

        sp_steps = Gtk.Label(
            label=_(
                "To connect your account: create a free app in Spotify Dashboard, add the Redirect URI below, paste the Client ID, and click Sign in."
            )
        )
        sp_steps.add_css_class("erm-dim")
        sp_steps.set_xalign(0.0)
        sp_steps.set_wrap(True)
        sp_adv_box.append(sp_steps)

        self._sp_client_entry = Gtk.Entry()
        self._sp_client_entry.set_placeholder_text(_("Spotify Client ID"))
        self._sp_client_entry.set_text(str(sp_data.get("client_id") or ""))
        self._sp_client_entry.set_hexpand(True)
        guard_text_field(self._sp_client_entry)
        sp_adv_box.append(self._row(_("Client ID"), self._sp_client_entry, ""))

        redir_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        redir_lbl = Gtk.Label(label="http://127.0.0.1:8888/callback")
        redir_lbl.set_selectable(True)
        redir_lbl.set_xalign(0.0)
        redir_lbl.set_hexpand(True)
        redir_lbl.add_css_class("erm-station-meta")
        redir_row.append(redir_lbl)
        copy_redir_btn = Gtk.Button(label=_("Copy Redirect URI"))
        copy_redir_btn.add_css_class("erm-btn")

        def _copy_redir(_b: Gtk.Button) -> None:
            disp = Gdk.Display.get_default()
            if disp is not None:
                disp.get_clipboard().set("http://127.0.0.1:8888/callback")

        copy_redir_btn.connect("clicked", _copy_redir)
        redir_row.append(copy_redir_btn)
        sp_adv_box.append(redir_row)

        sp_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._sp_connect_btn = Gtk.Button(label=_("Sign in with Spotify"))
        self._sp_connect_btn.add_css_class("erm-btn")
        self._sp_connect_btn.set_sensitive(bool(self._sp_client_entry.get_text().strip()))
        self._sp_client_entry.connect(
            "changed",
            lambda e: self._sp_connect_btn.set_sensitive(bool(e.get_text().strip())),
        )
        self._sp_connect_btn.connect(
            "clicked",
            lambda _b: self._on_spotify_connect(self._sp_client_entry.get_text().strip())
            if self._on_spotify_connect is not None
            else None,
        )
        sp_btn_row.append(self._sp_connect_btn)

        self._sp_disconnect_btn = Gtk.Button(label=_("Disconnect"))
        self._sp_disconnect_btn.add_css_class("erm-btn")
        self._sp_disconnect_btn.set_visible(sp_connected)
        self._sp_disconnect_btn.connect(
            "clicked",
            lambda _b: self._on_spotify_disconnect() if self._on_spotify_disconnect is not None else None,
        )
        sp_btn_row.append(self._sp_disconnect_btn)
        sp_adv_box.append(sp_btn_row)
        sp_exp.set_child(sp_adv_box)
        card_sp.append(sp_exp)
        page_music.append(card_sp)

        card_amz = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card_amz.add_css_class("erm-card")
        card_amz.append(self._heading("Amazon Music"))
        amz_info = Gtk.Label(
            label=_("Paste https://music.amazon.* links in the Music view to save Favorites and create Schedules.")
        )
        amz_info.add_css_class("erm-station-meta")
        amz_info.set_wrap(True)
        amz_info.set_xalign(0.0)
        card_amz.append(amz_info)
        page_music.append(card_amz)

        card_mpris = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_mpris.add_css_class("erm-card")
        card_mpris.append(self._heading("MPRIS"))
        self._mpris_sw = self._switch(bool(settings.get("mpris_bridge", True)), "mpris_bridge")
        card_mpris.append(
            self._row(
                _("MPRIS media bridge"),
                self._mpris_sw,
                _("Show and control active Spotify, Apple Music, or Amazon Music desktop/browser playback"),
            )
        )
        page_music.append(card_mpris)

        self._stack.add_named(page_music, "music")

        self._content_scroll.set_child(self._stack)
        body.append(self._content_scroll)
        self.append(body)

        self.select_category("window")
        self._ready = True

    def set_compact(self, compact: bool) -> None:
        """Switch between left sidebar (wide/max view) and top pill strip (small view)."""
        flag = bool(compact)
        if flag == self._compact:
            return
        self._compact = flag
        self._sidebar.set_visible(not flag)
        self._compact_nav_scroll.set_visible(flag)

    def select_category(self, category_id: str) -> None:
        if category_id not in self._sidebar_buttons:
            return
        self._selected_category = category_id
        self._stack.set_visible_child_name(category_id)
        for cid, btn in self._sidebar_buttons.items():
            if cid == category_id:
                btn.add_css_class("accent")
            else:
                btn.remove_css_class("accent")
        for cid, btn in self._compact_nav_buttons.items():
            if cid == category_id:
                btn.add_css_class("accent")
            else:
                btn.remove_css_class("accent")

    def set_catalog_info(self, count: int, source_label: str, loading: bool) -> None:
        self._catalog_lbl.set_text(_("{0} stations · {1}").format(count, source_label))
        self._refresh_btn.set_sensitive(not loading)

    def _on_ai_helper_selected(self, dd: Gtk.DropDown, _pspec) -> None:
        if not self._ready:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(self._ai_helper_ids):
            chosen = self._ai_helper_ids[idx]
            GLib.idle_add(self._emit_deferred, "ai_helper", chosen)

    def _on_ai_share_fav_state_set(self, sw: Gtk.Switch, state: bool) -> bool:
        if not self._ready:
            return False
        if state:
            self._ready = False
            try:
                sw.set_active(False)
                sw.set_state(False)
            finally:
                self._ready = True
            helper = self._active_helper
            if helper is None or not can_share_favorites(helper):
                self._ai_fav_confirm_box.set_visible(False)
                return True
            self._ai_fav_confirm_title.set_text(_("Send saved favorites to {0}?").format(destination(helper)))
            self._ai_fav_confirm_body.set_text(favorites_consent_text(helper))
            self._ai_fav_confirm_box.set_visible(True)
            return True
        self._ai_fav_confirm_box.set_visible(False)
        self._emit("ai_share_favorites", False)
        return False

    def _cancel_ai_share_fav(self) -> None:
        self._ai_fav_confirm_box.set_visible(False)

    def _accept_ai_share_fav(self) -> None:
        self._ai_fav_confirm_box.set_visible(False)
        if self._active_helper is None or not can_share_favorites(self._active_helper):
            return
        self._ready = False
        try:
            self._ai_share_fav_sw.set_active(True)
            self._ai_share_fav_sw.set_state(True)
        finally:
            self._ready = True
        self._emit("ai_share_favorites", True)

    def _emit_deferred(self, key: str, value: Any) -> bool:
        self._on_change(key, value)
        return False

    def set_ai_state(
        self,
        *,
        helpers: list[dict[str, Any]],
        loading: bool,
        ai_enabled: Any,
        current_helper: str,
        token_hint: bool,
        typed_only: bool = False,
        share_favorites: bool = False,
        active_helper: dict[str, Any] | None = None,
    ) -> None:
        self._ready = False
        self._ai_helpers_loading = bool(loading)
        try:
            prev_sig = self._active_helper.get("id") if isinstance(self._active_helper, dict) else None
            self._active_helper = dict(active_helper) if isinstance(active_helper, dict) else None
            new_sig = self._active_helper.get("id") if isinstance(self._active_helper, dict) else None
            if prev_sig != new_sig:
                self._ai_fav_confirm_box.set_visible(False)
            self._ai_enabled_setting = ai_enabled
            self._ai_typed_only = bool(typed_only)
            mode = _ai_mode_from_setting(ai_enabled)
            if mode in self._ai_mode_ids:
                self._ai_mode_dd.set_selected(self._ai_mode_ids.index(mode))
            if ai_enabled is False and self._trans_ask_busy:
                self._on_cancel_trans_ask()

            ids: list[str] = [""]
            labels: list[str] = [_("Automatic")]
            ready_count = 0
            for h in selectable_helpers(helpers):
                hid = str(h.get("id") or "").strip()
                if not hid or hid in ids:
                    continue
                name = str(h.get("name") or hid)
                is_ready = h.get("ready", h.get("signed_in")) is True
                if is_ready:
                    ready_count += 1
                tag = helper_tag(h)
                ids.append(hid)
                labels.append(f"{name} ({tag})")

            saved = (current_helper or "").strip()
            if saved and saved not in ids:
                ids.append(saved)
                labels.append(f"{saved} ({_('Not found')})")

            self._ai_helper_ids = ids
            sig = (tuple(ids), tuple(labels))
            if sig != self._ai_helper_sig:
                self._ai_helper_sig = sig
                self._ai_helper_dd.set_model(Gtk.StringList.new(labels))
            target_idx = ids.index(saved) if saved in ids else 0
            if self._ai_helper_dd.get_selected() != target_idx:
                self._ai_helper_dd.set_selected(target_idx)
            self._ai_token_hint_sw.set_active(bool(token_hint))
            self._ai_typed_only_sw.set_active(bool(typed_only))
            has_helper = self._active_helper is not None
            fav_ok = has_helper and can_share_favorites(self._active_helper)
            eff_fav = bool(share_favorites) and fav_ok
            self._ai_share_fav_sw.set_active(eff_fav)
            self._ai_share_fav_sw.set_state(eff_fav)
            self._ai_share_fav_sw.set_sensitive(not bool(typed_only) and fav_ok)
            self._ai_share_fav_sw.set_tooltip_text(
                _(SERVER_FAVORITES_NOTE) if has_helper and not fav_ok else _(FAVORITES_CONSENT_HINT)
            )
            if eff_fav or typed_only or not fav_ok:
                self._ai_fav_confirm_box.set_visible(False)
            if has_helper:
                self._ai_dest_lbl.set_text(
                    " ".join(
                        (
                            _("Ask AI sends your questions to {0}.").format(destination(self._active_helper)),
                            forwarding_warning(self._active_helper),
                        )
                    )
                )
            self._ai_dest_lbl.set_visible(has_helper)
            self._ai_refresh_btn.set_sensitive(not loading)

            if loading:
                self._ai_status_lbl.set_text(_("Scanning installed AI agents and model servers…"))
            elif ready_count > 0:
                self._ai_status_lbl.set_text(
                    _("{0} AI helper(s) ready. Ask AI runs without tools and never invents stream URLs.").format(
                        ready_count
                    )
                )
            else:
                self._ai_status_lbl.set_text(
                    _("No ready AI helper detected. Sign in to an agent, or start llama-server, LM Studio or Ollama.")
                )

            ollama_map: dict[str, str] = {}
            for h in helpers:
                if not isinstance(h, dict):
                    continue
                hid = str(h.get("id") or "")
                if not hid.startswith("ollama:"):
                    continue
                model_part = hid[7:]
                key = model_part.lower()
                ollama_map.setdefault(key, hid)
                if key.endswith(":latest"):
                    ollama_map.setdefault(key[:-7], hid)
            self._ai_ready_helpers = [
                h
                for h in selectable_helpers(helpers)
                if h.get("installed") is True and h.get("ready", h.get("signed_in")) is True
            ]
            self._installed_ollama_map = ollama_map
            if not loading:
                # Expire optimistic markers once a fresh inventory finishes; keep only those
                # not eligible for the capped helper list if they were just installed in this pass.
                self._session_installed_models.intersection_update(ollama_map.keys())
            self._update_trans_ask_ui()
            self._rebuild_trans_model_chips()
        finally:
            self._ready = True

        if not loading and self._pending_ai_refresh and self._on_refresh_ai_helpers is not None:
            self._pending_ai_refresh = False
            GLib.idle_add(self._trigger_pending_ai_refresh)

    def _trigger_pending_ai_refresh(self) -> bool:
        if self._on_refresh_ai_helpers is not None:
            self._on_refresh_ai_helpers()
        return False

    def _on_trans_search_changed(self, entry: Gtk.Entry) -> None:
        query = entry.get_text().strip()
        self._trans_search_seq += 1
        self._trans_search_btn.set_sensitive(not self._trans_search_in_flight)
        self._trans_model_results = search_translation_models(query, include_huggingface=False)
        self._rebuild_trans_model_chips()

    def _on_search_trans_models(self, *, online: bool = False) -> None:
        query = self._trans_search_entry.get_text().strip()
        if not query or not online:
            self._trans_search_seq += 1
            self._trans_search_btn.set_sensitive(not self._trans_search_in_flight)
            self._trans_model_results = search_translation_models(query, include_huggingface=False)
            self._rebuild_trans_model_chips()
            return
        if self._trans_search_in_flight:
            return
        self._trans_search_in_flight = True
        self._trans_search_seq += 1
        seq = self._trans_search_seq
        self._trans_search_btn.set_sensitive(False)

        def _worker() -> None:
            results: list[TranslationModelSpec] | None = None
            try:
                results = search_translation_models(query, include_huggingface=True)
            except Exception:
                results = None
            finally:
                GLib.idle_add(self._apply_trans_search_results, seq, query, results)

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_trans_search_results(
        self,
        seq: int,
        query: str,
        results: list[TranslationModelSpec] | None,
    ) -> bool:
        self._trans_search_in_flight = False
        self._trans_search_btn.set_sensitive(True)
        if seq != self._trans_search_seq:
            return False
        if self._trans_search_entry.get_text().strip() != query:
            return False
        if results is not None:
            self._trans_model_results = results
            self._rebuild_trans_model_chips()
        return False

    def _canonical_installed_ollama_id(self, spec_id: str) -> str | None:
        key = spec_id.lower()
        found = self._installed_ollama_map.get(key)
        if found is not None:
            return found
        if ":" not in key:
            return self._installed_ollama_map.get(f"{key}:latest")
        if key.endswith(":latest"):
            return self._installed_ollama_map.get(key[:-7])
        return None

    def _rebuild_trans_model_chips(self) -> None:
        while True:
            child = self._trans_models_flow.get_first_child()
            if child is None:
                break
            self._trans_models_flow.remove(child)
        for spec in self._trans_model_results[:8]:
            canonical_id = self._canonical_installed_ollama_id(spec.id)
            installed = canonical_id is not None or spec.id.lower() in self._session_installed_models
            if installed:
                text = f"✓ {spec.label} ({_('Installed')})"
            else:
                text = f"↓ {spec.label} ({spec.size_label})"
            btn = Gtk.Button()
            lbl = Gtk.Label(label=text)
            lbl.set_use_markup(False)
            lbl.set_ellipsize(2)  # Pango.EllipsizeMode.END
            lbl.set_max_width_chars(32)
            btn.set_child(lbl)
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.set_tooltip_text(f"{spec.id}\n{spec.description}")
            btn.set_sensitive(self._installing_model_id is None and (not installed or canonical_id is not None))
            if canonical_id is not None:
                btn.connect(
                    "clicked",
                    lambda _b, hid=canonical_id: self._emit("ai_helper", hid),
                )
            elif not installed:
                btn.connect("clicked", lambda _b, s=spec: self._start_trans_install(s))
            self._trans_models_flow.append(btn)

    def _start_trans_install(self, spec: TranslationModelSpec) -> None:
        if self._installing_model_id is not None:
            return
        cancel = threading.Event()
        self._installing_model_id = spec.id
        self._install_cancel = cancel
        self._trans_error_lbl.set_visible(False)
        self._trans_progress_lbl.set_text(f"{spec.id} · {_('Connecting to Ollama…')}")
        self._trans_progress_bar.set_fraction(0.0)
        self._trans_progress_row.set_visible(True)
        self._rebuild_trans_model_chips()

        def _on_progress(prog: TranslationModelPullProgress) -> None:
            schedule = False
            with self._progress_lock:
                self._latest_progress = (spec.id, prog)
                if not self._progress_idle_pending:
                    self._progress_idle_pending = True
                    schedule = True
            if schedule:
                GLib.idle_add(self._flush_trans_progress)

        def _worker() -> None:
            err: str | None = None
            cancelled = False
            try:
                pull_ollama_translation_model(
                    spec.id,
                    on_progress=_on_progress,
                    cancel=cancel,
                )
            except Exception as exc:
                if cancel.is_set():
                    cancelled = True
                else:
                    err = str(exc)
            GLib.idle_add(self._finish_trans_install, spec.id, err, cancelled)

        threading.Thread(target=_worker, daemon=True).start()

    def _flush_trans_progress(self) -> bool:
        with self._progress_lock:
            item = self._latest_progress
            self._progress_idle_pending = False
        if item is None:
            return False
        model_id, prog = item
        if self._installing_model_id != model_id:
            return False
        self._trans_progress_lbl.set_text(f"{model_id} · {prog.status}")
        if prog.fraction is not None:
            self._trans_progress_bar.set_fraction(prog.fraction)
        else:
            self._trans_progress_bar.pulse()
        return False

    def _cancel_trans_install(self) -> None:
        if self._install_cancel is not None:
            self._install_cancel.set()

    def shutdown(self) -> None:
        """Cancel any active advisor or model pull worker and wait briefly for cleanup."""
        if self._install_cancel is not None:
            self._install_cancel.set()
        self._trans_ask_seq += 1
        if self._trans_ask_running:
            self._trans_ask_runner.cancel()
        worker = self._trans_ask_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.5)
        self._trans_ask_thread = None
        self._trans_ask_busy = False
        self._trans_ask_running = False
        self._trans_ask_cancelling = False
        self._trans_ask_runner.release()

    def _toggle_trans_ask(self) -> None:
        if self._ai_enabled_setting is False:
            self._trans_ask_open = False
            self._update_trans_ask_ui()
            return
        self._trans_ask_open = not self._trans_ask_open
        if not self._trans_ask_open and self._trans_ask_busy:
            self._on_cancel_trans_ask()
        self._update_trans_ask_ui()

    def _update_trans_ask_ui(self) -> None:
        allowed = self._ai_enabled_setting is not False and bool(self._ai_ready_helpers)
        self._trans_ask_btn.set_visible(allowed)
        if not allowed:
            self._trans_ask_open = False
        self._trans_ask_box.set_visible(allowed and self._trans_ask_open)
        helper = self._active_helper
        if helper is not None:
            self._trans_ask_dest_lbl.set_text(
                " ".join(
                    (
                        _("Ask AI sends your question to {0}.").format(destination(helper)),
                        forwarding_warning(helper),
                    )
                )
            )
        else:
            self._trans_ask_dest_lbl.set_text(
                _("Your configured AI helper is not available right now. Choose an available helper above to continue.")
            )
        can_ask = allowed and helper is not None and not self._trans_ask_busy and not self._trans_ask_cancelling
        self._trans_ask_entry.set_sensitive(can_ask)
        self._trans_ask_submit_btn.set_visible(not (self._trans_ask_busy or self._trans_ask_cancelling))
        self._trans_ask_submit_btn.set_sensitive(can_ask)
        self._trans_ask_cancel_btn.set_visible(self._trans_ask_busy or self._trans_ask_cancelling)
        self._trans_ask_cancel_btn.set_sensitive(not self._trans_ask_cancelling)
        self._trans_ask_cancel_btn.set_label(_("Cancelling…") if self._trans_ask_cancelling else _("Cancel"))

    def _on_cancel_trans_ask(self) -> None:
        if not self._trans_ask_busy:
            return
        self._trans_ask_seq += 1
        self._trans_ask_cancelling = True
        if self._trans_ask_running:
            self._trans_ask_runner.cancel()
        self._update_trans_ask_ui()

    def _on_submit_trans_ask(self) -> None:
        helper = self._active_helper
        if (
            self._ai_enabled_setting is False
            or helper is None
            or self._trans_ask_busy
            or self._trans_ask_cancelling
        ):
            return
        helper_id = str(helper.get("id") or "").strip()
        helper_name = str(helper.get("name") or helper_id).strip()
        if not helper_id:
            return
        query = self._trans_ask_entry.get_text().strip()
        if not query:
            query = _("Recommend and install the best local translation model for live radio captions.")
        lang_code = system_language() if self._settings_lang == "auto" else self._settings_lang
        prompt = build_translation_advisor_prompt(
            query,
            language_code=lang_code,
        )
        self._trans_ask_seq += 1
        seq = self._trans_ask_seq
        self._trans_ask_busy = True
        self._trans_ask_running = True
        self._trans_ask_cancelling = False
        self._trans_ask_answer_lbl.set_text(_("Asking {0}…").format(helper_name))
        self._trans_ask_answer_lbl.set_visible(True)
        self._trans_ask_actions_flow.set_visible(False)
        self._update_trans_ask_ui()

        def _worker() -> None:
            ans: TranslationAdvisorAnswer | None = None
            err: str | None = None
            try:
                try:
                    raw = self._trans_ask_runner.run(helper_id, prompt, task="ask-translation-advisor")
                finally:
                    # Clear before parsing so a late Cancel never calls runner.cancel() on an idle runner.
                    self._trans_ask_running = False
                ans = parse_translation_advisor_answer(raw, helper_name=helper_name)
            except Exception as exc:
                err = str(exc)
            GLib.idle_add(self._finish_trans_ask, seq, ans, err)

        worker = threading.Thread(target=_worker, daemon=True)
        self._trans_ask_thread = worker
        worker.start()

    def _finish_trans_ask(
        self,
        seq: int,
        answer: TranslationAdvisorAnswer | None,
        err: str | None,
    ) -> bool:
        self._trans_ask_busy = False
        self._trans_ask_cancelling = False
        self._trans_ask_thread = None
        if seq != self._trans_ask_seq:
            self._trans_ask_answer_lbl.set_text("")
            self._trans_ask_answer_lbl.set_visible(False)
            self._update_trans_ask_ui()
            return False
        while (child := self._trans_ask_actions_flow.get_first_child()) is not None:
            self._trans_ask_actions_flow.remove(child)
        if err is not None:
            self._trans_ask_answer_lbl.set_text(err)
            self._trans_ask_answer_lbl.set_visible(True)
            self._trans_ask_actions_flow.set_visible(False)
        elif answer is not None:
            self._trans_ask_answer_lbl.set_text(answer.text)
            self._trans_ask_answer_lbl.set_visible(bool(answer.text))
            for action in answer.actions:
                btn = Gtk.Button()
                lbl = Gtk.Label(label=action.label)
                lbl.set_use_markup(False)
                lbl.set_ellipsize(2)
                lbl.set_max_width_chars(32)
                btn.set_child(lbl)
                btn.add_css_class("erm-btn")
                btn.set_focus_on_click(False)
                btn.set_tooltip_text(action.value)
                btn.connect("clicked", lambda _b, a=action: self._apply_trans_advisor_action(a))
                self._trans_ask_actions_flow.append(btn)
            self._trans_ask_actions_flow.set_visible(bool(answer.actions))
        self._update_trans_ask_ui()
        return False

    def _apply_trans_advisor_action(self, action: TranslationAdvisorAction) -> None:
        if action.action_type == "install_translation_model":
            key = action.value.lower()
            canonical = self._installed_ollama_map.get(key)
            if canonical is not None:
                self._emit("ai_helper", canonical)
                return
            if key in self._session_installed_models:
                return
            spec = next(
                (s for s in TRANSLATION_MODEL_CATALOG if s.id.lower() == key),
                TranslationModelSpec(
                    id=action.value,
                    label=action.value,
                    description=_("Pull directly from Ollama / Hugging Face"),
                    size_label="",
                ),
            )
            self._start_trans_install(spec)

    def _finish_trans_install(
        self,
        model_id: str,
        error: str | None,
        cancelled: bool = False,
    ) -> bool:
        self._installing_model_id = None
        self._install_cancel = None
        self._trans_progress_row.set_visible(False)
        if error:
            self._trans_error_lbl.set_text(error)
            self._trans_error_lbl.set_visible(True)
        elif cancelled:
            self._trans_error_lbl.set_visible(False)
        else:
            self._session_installed_models.add(model_id.lower())
            self._trans_error_lbl.set_visible(False)
            if self._ai_helpers_loading:
                self._pending_ai_refresh = True
            elif self._on_refresh_ai_helpers is not None:
                self._on_refresh_ai_helpers()
        self._rebuild_trans_model_chips()
        return False

    def sync_toggles(
        self,
        *,
        skin_id: str,
        show_borders: bool,
        auto_rotate: bool,
        day_night: bool = True,
        hide_map: bool | None = None,
    ) -> None:
        self._ready = False
        if skin_id in self._skin_ids:
            self._skin_dd.set_selected(self._skin_ids.index(skin_id))
        self._borders_sw.set_active(show_borders)
        self._rot_sw.set_active(auto_rotate)
        self._day_night_sw.set_active(day_night)
        if hide_map is not None:
            self._hide_map_sw.set_active(bool(hide_map))
        self._ready = True

    def _heading(self, text: str) -> Gtk.Label:
        lbl = Gtk.Label(label=text.upper())
        lbl.add_css_class("erm-section-title")
        lbl.set_xalign(0.0)
        return lbl

    def _row(self, label: str, widget: Gtk.Widget, tooltip: str) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lbl = Gtk.Label(label=label)
        lbl.add_css_class("erm-station-name")
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        lbl.set_tooltip_text(tooltip)
        widget.set_tooltip_text(tooltip)
        widget.set_valign(Gtk.Align.CENTER)
        row.append(lbl)
        row.append(widget)
        return row

    def _dropdown(self, ids: list[str], labels: list[str], current: str, key: str) -> Gtk.DropDown:
        dd = Gtk.DropDown.new_from_strings(labels)
        idx = ids.index(current) if current in ids else 0
        dd.set_selected(idx)
        dd.connect(
            "notify::selected",
            lambda d, _p: self._emit(key, ids[d.get_selected()]) if 0 <= d.get_selected() < len(ids) else None,
        )
        return dd

    def _switch(self, active: bool, key: str) -> Gtk.Switch:
        sw = Gtk.Switch()
        sw.set_active(active)
        sw.connect("notify::active", lambda s, _p: self._emit(key, bool(s.get_active())))
        return sw

    def _on_clear_apple_tokens(self, _btn: Gtk.Button) -> None:
        if self._on_apple_tokens_saved is not None:
            self._on_apple_tokens_saved("", "")
        am_cur = (
            self._streaming_auth.get_apple_music()
            if getattr(self, "_streaming_auth", None) is not None
            else {}
        )
        if am_cur.get("developer_token") and am_cur.get("user_token"):
            self._am_status_lbl.set_text(_("Connected · Private library"))
        elif am_cur.get("developer_token"):
            self._am_status_lbl.set_text(_("Catalog API only"))
        else:
            self._am_dev_entry.set_text("")
            self._am_user_entry.set_text("")
            self._am_status_lbl.set_text(_("Search ready · External player"))

    def refresh_streaming_status(
        self,
        *,
        spotify_connected: bool,
        spotify_client_id: str | None = None,
        apple_configured: bool | None = None,
    ) -> None:
        self._sp_status_lbl.set_text(
            _("Connected · Remote control") if spotify_connected else _("Links only · Not connected")
        )
        self._sp_disconnect_btn.set_visible(spotify_connected)
        if spotify_client_id is not None and spotify_client_id != self._sp_client_entry.get_text().strip():
            self._sp_client_entry.set_text(spotify_client_id)
        if apple_configured is not None:
            am_cur = self._streaming_auth.get_apple_music() if getattr(self, "_streaming_auth", None) is not None else {}
            if apple_configured and am_cur.get("user_token"):
                self._am_status_lbl.set_text(_("Connected · Private library"))
            elif apple_configured:
                self._am_status_lbl.set_text(_("Catalog API only"))
            else:
                self._am_status_lbl.set_text(_("Search ready · External player"))

    def _emit(self, key: str, value: Any) -> None:
        if self._ready:
            self._on_change(key, value)
