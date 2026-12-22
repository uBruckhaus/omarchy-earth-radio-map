"""GTK 4 Ask AI workspace: Topics scout, Station finder, Now playing context & Listening briefing."""

from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.ask_ai import (
    AGENT_TOKEN_HINT,
    ASK_CATEGORIES,
    FAVORITES_CONSENT_HINT,
    SERVER_FAVORITES_NOTE,
    MAX_ANSWER_CHARS,
    MAX_PROMPT_CHARS,
    PlaylistAction,
    RadioAiAnswer,
    StationFilterAction,
    TopicSearchAction,
    can_share_favorites,
    destination,
    favorites_consent_text,
    format_context_summary,
    forwarding_warning,
    helper_tag,
    is_agent_helper,
    offline_choice_text,
    selectable_helpers,
)
from radio.categories import CATEGORY_BY_ID
from radio.i18n import N_, _
from radio.streaming import StreamingItem

from .input_guard import guard_text_field

CATEGORY_SPECS: tuple[tuple[str, str, str], ...] = (
    ("topics", "🎙", N_("Topics scout")),
    ("stations", "🌍", N_("Station finder")),
    ("playlists", "♫", N_("Playlists")),
    ("now_playing", "🎵", N_("Now playing")),
    ("briefing", "📋", N_("Listening briefing")),
    ("programme", "📅", N_("Programme & schedule")),
)
# "programme" is answered by radio/programme_ai.py (an intent + guide data), not by ask_radio_ai
VIEW_CATEGORIES: tuple[str, ...] = ASK_CATEGORIES + ("programme",)


def _category_description(cat: str) -> str:
    if cat == "topics":
        return _(
            "Find out which public broadcasters and shows cover a topic, with clickable Topic Search suggestions."
        )
    if cat == "stations":
        return _(
            "Describe a mood, genre, or region to discover matching radio categories and station filters."
        )
    if cat == "programme":
        return _(
            "Find programmes in the guides of public stations and schedule, list, move or delete starts. "
            "Works without an AI helper, too."
        )
    if cat == "playlists":
        return _(
            "Create, rename, sort, add to, or clean up mixed playlists combining podcasts and music streaming items."
        )
    if cat == "now_playing":
        return _(
            "Get concise background on the active station, current song, or on-demand episode (never song lyrics)."
        )
    return _(
        "Build a structured multi-angle listening briefing with clickable Topic Search queries across broadcasters."
    )


def _category_placeholder(cat: str) -> str:
    if cat == "topics":
        return _("Ask which broadcasters or shows cover a topic…")
    if cat == "stations":
        return _("Describe a mood, genre, city, or vibe (e.g. late-night Tokyo jazz)…")
    if cat == "playlists":
        return _("Ask to create, sort, expand, rename, or clean up a playlist…")
    if cat == "now_playing":
        return _("Ask about the current station, artist, or episode…")
    if cat == "programme":
        return _("What's on tonight? Start a station tomorrow at 7…")
    return _("Enter a topic for a multi-angle listening briefing…")


def _category_examples(cat: str, ctx: dict[str, Any] | None) -> list[str]:
    if cat == "topics":
        return [
            _("Which public radio shows cover European energy transition in German or English?"),
            _("Good science and AI audio reports on Dlf, ARD, BBC, or NPR"),
            _("Investigative journalism podcasts on climate and oceans"),
        ]
    if cat == "stations":
        return [
            _("Late-night mellow jazz and lo-fi radio stations in HD"),
            _("Public news and culture stations in France and Switzerland"),
            _("Upbeat indie rock and electronic stations from Europe"),
        ]
    if cat == "programme":
        return [
            _("What's on Deutschlandfunk tomorrow evening?"),
            _("Science programmes this week"),
            _("Start WDR 5 tomorrow at 7 for an hour"),
            _("Show my scheduled starts"),
        ]
    if cat == "playlists":
        return [
            _('Create a playlist "Evening Classics" with Pink Floyd, Dire Straits and Queen'),
            _("Show me jazz and blues tracks to choose from for a new playlist"),
            _("Add five space podcast episodes to my existing playlist"),
            _("Sort my playlist by artist A–Z"),
            _("Duplicate my Morning Mix playlist as Weekend"),
        ]
    if cat == "now_playing":
        if isinstance(ctx, dict) and ctx.get("mode") == "on_demand" and isinstance(ctx.get("contribution"), dict):
            title = (ctx["contribution"].get("title") or "").strip()
            if title:
                return [
                    _("Give me background context and related topics for this episode"),
                    _("What other public broadcasters cover this theme?"),
                    _("Suggest follow-up listening angles on this topic"),
                ]
        if isinstance(ctx, dict) and ctx.get("mode") == "live" and ctx.get("stream_title"):
            return [
                _("Tell me about the currently playing track and artist"),
                _("What makes this station's musical style distinctive?"),
                _("Recommend similar radio genres and stations to explore next"),
            ]
        return [
            _("Tell me about the currently playing station and its style"),
            _("Tell me about the currently playing track and artist"),
            _("Suggest related radio topics and stations based on what is playing"),
        ]
    return [
        _("Create a 3-angle listening briefing on artificial intelligence regulation"),
        _("Build a weekend listening briefing on space exploration across BBC, NPR, and Dlf"),
        _("Give me a multi-perspective briefing on the global clean-energy shift"),
    ]


class AskAiView(Gtk.Box):
    """Modular Ask AI workspace shown under the Ask AI tab (Ctrl+0)."""

    def __init__(
        self,
        *,
        on_ask: Callable[[str, str], None],
        on_cancel: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_select_helper: Callable[[str], None],
        on_refresh_helpers: Callable[[], None],
        on_dismiss_token_hint: Callable[[bool], None],
        on_copy_answer: Callable[[str], None],
        on_run_topic_search: Callable[[TopicSearchAction], None],
        on_apply_station_filter: Callable[[StationFilterAction], None],
        on_set_typed_only: Callable[[bool], None] | None = None,
        on_set_share_favorites: Callable[[bool], None] | None = None,
        on_play_streaming: Callable[[StreamingItem], None] | None = None,
        on_toggle_favorite_streaming: Callable[[StreamingItem], bool] | None = None,
        on_schedule_streaming: Callable[[StreamingItem], None] | None = None,
        is_streaming_favorite: Callable[[StreamingItem], bool] | None = None,
        on_apply_playlist_action: Callable[[PlaylistAction, Callable[[bool, str], None]], None] | None = None,
        on_add_streaming_to_playlist: Callable[[StreamingItem], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("erm-ask-view")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_margin_top(12)
        self.set_margin_bottom(10)
        self.set_margin_start(14)
        self.set_margin_end(14)

        self._on_ask = on_ask
        self._on_cancel = on_cancel
        self._on_open_settings = on_open_settings
        self._on_select_helper = on_select_helper
        self._on_refresh_helpers = on_refresh_helpers
        self._on_dismiss_token_hint = on_dismiss_token_hint
        self._on_copy_answer = on_copy_answer
        self._on_run_topic_search = on_run_topic_search
        self._on_apply_station_filter = on_apply_station_filter
        self._on_set_typed_only = on_set_typed_only
        self._on_set_share_favorites = on_set_share_favorites
        self._on_play_streaming = on_play_streaming
        self._on_toggle_fav_streaming = on_toggle_favorite_streaming
        self._on_schedule_streaming = on_schedule_streaming
        self._is_streaming_fav = is_streaming_favorite
        self._on_apply_playlist_action = on_apply_playlist_action
        self._on_add_streaming_to_playlist = on_add_streaming_to_playlist

        self._category: str = "topics"
        self._running: bool = False
        self._cancelling: bool = False
        self._pulse_id: int = 0
        self._all_helpers: list[dict[str, Any]] = []
        self._selected_helper_id: str = ""
        self._helper_dd_ids: list[str] = [""]
        self._helper_dd_sig: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._syncing_helper_dd: bool = False
        self._active_helper: dict[str, Any] | None = None
        self._helpers_loading: bool = False
        self._token_hint_enabled: bool = True
        self._token_hint_closed_session: bool = False
        self._typed_only: bool = False
        self._share_favorites: bool = False
        self._syncing_privacy: bool = False
        self._context: dict[str, Any] = {}
        self._last_question: str = ""
        self._last_answer: RadioAiAnswer | None = None
        self._last_widget: Gtk.Widget | None = None    # a programme answer card (ui/programme_answer.py)
        self._streaming_results: list[StreamingItem] = []
        self._last_error: str | None = None

        self._cat_btns: dict[str, Gtk.Button] = {}
        self._example_btns: list[Gtk.Button] = []

        # 1. Slim top progress bar (visible while running)
        self._progress = Gtk.ProgressBar()
        self._progress.add_css_class("erm-ask-progress")
        self._progress.set_visible(False)
        self.append(self._progress)

        # 2. Scrollable content area
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_margin_bottom(14)
        scroller.set_child(body)
        self.append(scroller)

        # Header strip: Title + Status pill + AI agent / model server selector + Refresh + Settings › AI
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title_box.set_hexpand(True)
        title_lbl = Gtk.Label(label=f"✨ {_('Ask AI')}")
        title_lbl.add_css_class("erm-title")
        title_lbl.set_xalign(0.0)
        title_box.append(title_lbl)

        self._helper_pill = Gtk.Label(label="")
        self._helper_pill.set_use_markup(False)
        self._helper_pill.add_css_class("erm-ask-pill")
        self._helper_pill.set_ellipsize(Pango.EllipsizeMode.END)
        self._helper_pill.set_max_width_chars(28)
        title_box.append(self._helper_pill)
        hdr.append(title_box)

        self._helper_dd = Gtk.DropDown.new_from_strings([_("Automatic")])
        self._helper_dd.set_selected(0)
        self._helper_dd.set_tooltip_text(_("Choose an AI agent or model server"))
        self._helper_dd.connect("notify::selected", self._on_helper_dd_selected)
        hdr.append(self._helper_dd)

        self._refresh_helpers_btn = Gtk.Button(label="↻")
        self._refresh_helpers_btn.add_css_class("erm-icon-btn")
        self._refresh_helpers_btn.set_focus_on_click(False)
        self._refresh_helpers_btn.set_tooltip_text(_("Rescan installed AI agents and model servers"))
        self._refresh_helpers_btn.connect("clicked", lambda _b: self._on_refresh_helpers())
        hdr.append(self._refresh_helpers_btn)

        settings_btn = Gtk.Button(label=_("Settings › AI"))
        settings_btn.add_css_class("erm-btn")
        settings_btn.set_focus_on_click(False)
        settings_btn.connect("clicked", lambda _b: self._on_open_settings())
        hdr.append(settings_btn)
        body.append(hdr)

        # 3a. Where every send goes: the destination and the forwarding warning, ALWAYS visible while a
        # helper would get the question (never tied to the dismissible token hint, never closable)
        self._dest_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._dest_card.add_css_class("erm-ask-card-accent")
        self._dest_card.set_visible(False)
        self._dest_lbl = Gtk.Label(label="")
        self._dest_lbl.set_use_markup(False)
        self._dest_lbl.add_css_class("erm-station-name")
        self._dest_lbl.set_xalign(0.0)
        self._dest_lbl.set_wrap(True)
        self._dest_card.append(self._dest_lbl)
        self._forward_lbl = Gtk.Label(label="")
        self._forward_lbl.set_use_markup(False)
        self._forward_lbl.add_css_class("erm-station-meta")
        self._forward_lbl.set_xalign(0.0)
        self._forward_lbl.set_wrap(True)
        self._dest_card.append(self._forward_lbl)
        body.append(self._dest_card)

        # 3b. Closable token hint banner (an AI agent's tokens only; hidden when ai_token_hint == False)
        self._token_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._token_banner.add_css_class("erm-ask-card-accent")
        self._token_banner.set_visible(False)

        hint_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        hint_col.set_hexpand(True)
        self._token_title = Gtk.Label(label="")
        self._token_title.set_use_markup(False)
        self._token_title.add_css_class("erm-station-name")
        self._token_title.set_xalign(0.0)
        self._token_title.set_wrap(True)
        hint_col.append(self._token_title)

        # shown for an AI agent only (_sync_helper_ui); the forwarding warning lives in _dest_card
        self._token_sub = Gtk.Label(label=_(AGENT_TOKEN_HINT))
        self._token_sub.set_use_markup(False)
        self._token_sub.add_css_class("erm-station-meta")
        self._token_sub.set_xalign(0.0)
        self._token_sub.set_wrap(True)
        hint_col.append(self._token_sub)

        never_btn = Gtk.Button(label=_("Don't show again"))
        never_btn.add_css_class("erm-btn")
        never_btn.set_focus_on_click(False)
        never_btn.set_halign(Gtk.Align.START)
        never_btn.set_margin_top(3)
        never_btn.connect("clicked", lambda _b: self._close_token_hint(forever=True))
        hint_col.append(never_btn)
        self._token_banner.append(hint_col)

        close_hint_btn = Gtk.Button(label="✕")
        close_hint_btn.add_css_class("erm-collapse-btn")
        close_hint_btn.set_valign(Gtk.Align.START)
        close_hint_btn.set_focus_on_click(False)
        close_hint_btn.set_tooltip_text(_("Dismiss"))
        close_hint_btn.connect("clicked", lambda _b: self._close_token_hint(forever=False))
        self._token_banner.append(close_hint_btn)
        body.append(self._token_banner)

        # 4. Category toggle chips
        cat_scroll = Gtk.ScrolledWindow()
        cat_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        cat_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for cid, emoji, label_key in CATEGORY_SPECS:
            btn = Gtk.Button(label=f"{emoji} {_(label_key)}")
            btn.add_css_class("erm-chip")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, c=cid: self._set_category(c))
            self._cat_btns[cid] = btn
            cat_row.append(btn)
        cat_scroll.set_child(cat_row)
        body.append(cat_scroll)

        # 5. Category description + clickable example prompt chips card
        desc_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        desc_card.add_css_class("erm-ask-card")
        self._cat_title_lbl = Gtk.Label(label="")
        self._cat_title_lbl.set_use_markup(False)
        self._cat_title_lbl.add_css_class("erm-station-name")
        self._cat_title_lbl.set_xalign(0.0)
        desc_card.append(self._cat_title_lbl)

        self._cat_desc_lbl = Gtk.Label(label="")
        self._cat_desc_lbl.set_use_markup(False)
        self._cat_desc_lbl.add_css_class("erm-station-meta")
        self._cat_desc_lbl.set_xalign(0.0)
        self._cat_desc_lbl.set_wrap(True)
        desc_card.append(self._cat_desc_lbl)

        self._examples_flow = Gtk.FlowBox()
        self._examples_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._examples_flow.set_homogeneous(False)
        self._examples_flow.set_row_spacing(5)
        self._examples_flow.set_column_spacing(5)
        self._examples_flow.set_max_children_per_line(3)
        desc_card.append(self._examples_flow)
        body.append(desc_card)

        # 6. Active Context Card (auto-shown when station/song/episode is active)
        self._context_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._context_card.add_css_class("erm-ask-card-accent")
        self._context_card.set_visible(False)

        ctx_badge = Gtk.Label(label=_("CONTEXT"))
        ctx_badge.add_css_class("erm-slot-badge")
        ctx_badge.set_valign(Gtk.Align.CENTER)
        self._context_card.append(ctx_badge)

        self._context_lbl = Gtk.Label(label="")
        self._context_lbl.set_use_markup(False)
        self._context_lbl.add_css_class("erm-station-meta")
        self._context_lbl.set_xalign(0.0)
        self._context_lbl.set_hexpand(True)
        self._context_lbl.set_wrap(True)
        self._context_card.append(self._context_lbl)
        body.append(self._context_card)

        # 6b. Inline confirmation banner before sending saved favorites to an AI helper
        self._fav_confirm_banner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._fav_confirm_banner.add_css_class("erm-ask-card-accent")
        self._fav_confirm_banner.set_visible(False)

        self._fav_confirm_title = Gtk.Label(label="")
        self._fav_confirm_title.set_use_markup(False)
        self._fav_confirm_title.add_css_class("erm-station-name")
        self._fav_confirm_title.set_xalign(0.0)
        self._fav_confirm_title.set_wrap(True)
        self._fav_confirm_banner.append(self._fav_confirm_title)

        self._fav_confirm_body = Gtk.Label(label="")
        self._fav_confirm_body.set_use_markup(False)
        self._fav_confirm_body.add_css_class("erm-station-meta")
        self._fav_confirm_body.set_xalign(0.0)
        self._fav_confirm_body.set_wrap(True)
        self._fav_confirm_banner.append(self._fav_confirm_body)

        fav_confirm_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._fav_cancel_btn = Gtk.Button(label=_("Cancel"))
        self._fav_cancel_btn.add_css_class("erm-btn")
        self._fav_cancel_btn.set_focus_on_click(False)
        self._fav_cancel_btn.connect("clicked", lambda _b: self._on_fav_confirm_cancel())
        fav_confirm_btns.append(self._fav_cancel_btn)

        self._fav_accept_btn = Gtk.Button(label=_("Include favorites"))
        self._fav_accept_btn.add_css_class("erm-btn")
        self._fav_accept_btn.add_css_class("accent")
        self._fav_accept_btn.set_focus_on_click(False)
        self._fav_accept_btn.connect("clicked", lambda _b: self._on_fav_confirm_accept())
        fav_confirm_btns.append(self._fav_accept_btn)
        self._fav_confirm_banner.append(fav_confirm_btns)
        body.append(self._fav_confirm_banner)

        # 7. Prompt composer card
        composer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        composer.add_css_class("erm-ask-card")

        self._entry = Gtk.Entry()
        self._entry.add_css_class("erm-search")
        self._entry.set_hexpand(True)
        guard_text_field(self._entry, max_length=MAX_PROMPT_CHARS)
        self._entry.connect("activate", lambda _e: self._submit())
        composer.append(self._entry)

        privacy_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._typed_only_chk = Gtk.CheckButton.new_with_label(_("Only send what I typed"))
        self._typed_only_chk.set_focus_on_click(False)
        self._typed_only_chk.set_tooltip_text(
            _("Limit the request to the text you type — no playing station, recent songs, or station list.")
        )
        self._typed_only_chk.connect("toggled", self._on_typed_only_toggled)
        privacy_row.append(self._typed_only_chk)

        self._share_fav_chk = Gtk.CheckButton.new_with_label(_("Include saved favorites"))
        self._share_fav_chk.set_focus_on_click(False)
        self._share_fav_chk.set_tooltip_text(
            _("Send saved favorite station names (including custom nicknames) with Programme & schedule AI prompts.")
        )
        self._share_fav_chk.connect("toggled", self._on_share_fav_toggled)
        privacy_row.append(self._share_fav_chk)
        composer.append(privacy_row)

        action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_spinner = Gtk.Spinner()
        self._status_spinner.set_size_request(15, 15)
        self._status_spinner.set_visible(False)
        action_row.append(self._status_spinner)

        self._composer_hint = Gtk.Label(label="")
        self._composer_hint.set_use_markup(False)
        self._composer_hint.add_css_class("erm-station-meta")
        self._composer_hint.set_xalign(0.0)
        self._composer_hint.set_hexpand(True)
        self._composer_hint.set_wrap(True)
        action_row.append(self._composer_hint)

        self._clear_btn = Gtk.Button(label=_("Clear"))
        self._clear_btn.add_css_class("erm-btn")
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.connect("clicked", lambda _b: self._clear_all())
        action_row.append(self._clear_btn)

        self._ask_btn = Gtk.Button(label=f"✨ {_('Ask')}")
        self._ask_btn.add_css_class("erm-btn")
        self._ask_btn.add_css_class("accent")
        self._ask_btn.set_focus_on_click(False)
        self._ask_btn.connect("clicked", lambda _b: self._on_ask_or_cancel())
        action_row.append(self._ask_btn)
        composer.append(action_row)
        body.append(composer)

        # 8. Error banner
        self._error_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._error_banner.add_css_class("erm-topic-banner")
        self._error_banner.set_visible(False)

        self._error_lbl = Gtk.Label(label="")
        self._error_lbl.set_use_markup(False)
        self._error_lbl.add_css_class("erm-err-text")
        self._error_lbl.set_xalign(0.0)
        self._error_lbl.set_hexpand(True)
        self._error_lbl.set_wrap(True)
        self._error_lbl.set_selectable(True)
        self._error_banner.append(self._error_lbl)

        self._error_settings_btn = Gtk.Button(label=_("Settings › AI"))
        self._error_settings_btn.add_css_class("erm-btn")
        self._error_settings_btn.set_focus_on_click(False)
        self._error_settings_btn.set_visible(False)
        self._error_settings_btn.connect("clicked", lambda _b: self._on_open_settings())
        self._error_banner.append(self._error_settings_btn)

        err_close = Gtk.Button(label="✕")
        err_close.add_css_class("erm-collapse-btn")
        err_close.set_focus_on_click(False)
        err_close.set_tooltip_text(_("Dismiss"))
        err_close.connect("clicked", lambda _b: self.set_error(None))
        self._error_banner.append(err_close)
        body.append(self._error_banner)

        # 9. Plain-text Answer card container
        self._answer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._answer_box.set_visible(False)
        body.append(self._answer_box)

        self._sync_category_ui()
        self._sync_helper_ui()
        self._sync_privacy_ui()
        self._sync_running_ui()

    # --- Public API ---

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def active_category(self) -> str:
        return self._category

    def open_with(self, category: str, prompt: str = "") -> None:
        if not self._running:
            if category in VIEW_CATEGORIES:
                self._category = category
                self._sync_category_ui()
            if prompt:
                self._entry.set_text(prompt[:MAX_PROMPT_CHARS])
                self._entry.set_position(-1)
        GLib.idle_add(self._grab_entry_focus)

    def focus_prompt(self) -> None:
        self._entry.grab_focus()

    def has_input_focus(self) -> bool:
        return self._entry.has_focus() or (self._entry.get_focus_child() is not None)

    def clear_input_or_unfocus(self) -> bool:
        if not self.has_input_focus():
            return False
        if self._entry.get_text():
            self._entry.set_text("")
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            root.set_focus(None)
        return True

    def set_helper_state(
        self,
        active_helper: dict[str, Any] | None,
        *,
        helpers: list[dict[str, Any]] | None = None,
        selected_helper_id: str = "",
        token_hint_enabled: bool,
        helpers_loading: bool = False,
    ) -> None:
        prev_sig = self._active_helper.get("id") if isinstance(self._active_helper, dict) else None
        self._active_helper = dict(active_helper) if isinstance(active_helper, dict) else None
        new_sig = self._active_helper.get("id") if isinstance(self._active_helper, dict) else None
        if prev_sig != new_sig:
            self._fav_confirm_banner.set_visible(False)
        if helpers is not None:
            self._all_helpers = list(helpers)
        self._selected_helper_id = (selected_helper_id or "").strip()
        self._token_hint_enabled = bool(token_hint_enabled)
        self._helpers_loading = bool(helpers_loading)
        self._sync_helper_dropdown()
        self._sync_helper_ui()
        self._sync_privacy_ui()

    def reset_session_token_hint(self) -> None:
        self._token_hint_closed_session = False
        self._sync_helper_ui()

    def set_privacy_state(self, *, typed_only: bool, share_favorites: bool) -> None:
        self._typed_only = bool(typed_only)
        self._share_favorites = bool(share_favorites)
        if self._share_favorites or self._typed_only:
            self._fav_confirm_banner.set_visible(False)
        self._sync_privacy_ui()

    def set_context(self, context: dict[str, Any]) -> None:
        prev_mode = self._context.get("mode")
        prev_title = self._context.get("stream_title")
        prev_contrib = (self._context.get("contribution") or {}).get("title") if isinstance(self._context.get("contribution"), dict) else ""
        self._context = dict(context or {})
        summary = format_context_summary(self._context)
        if summary and not self._typed_only:
            self._context_lbl.set_text(summary)
            self._context_card.set_visible(True)
        else:
            self._context_card.set_visible(False)

        new_contrib = (self._context.get("contribution") or {}).get("title") if isinstance(self._context.get("contribution"), dict) else ""
        if self._category == "now_playing" and (
            prev_mode != self._context.get("mode")
            or prev_title != self._context.get("stream_title")
            or prev_contrib != new_contrib
        ):
            self._rebuild_examples()

    def set_status(self, text: str) -> None:
        """Progress text while running (e.g. "Loading programmes 3/12…")."""
        if self._running and not self._cancelling and text:
            self._composer_hint.set_text(text)

    def set_running(self, running: bool, *, cancelling: bool = False) -> None:
        self._running = bool(running)
        self._cancelling = bool(cancelling) if self._running else False
        self._sync_running_ui()

    def set_error(self, message: str | None, *, show_settings_link: bool = False) -> None:
        self._last_error = message
        if message:
            self._error_lbl.set_text(message)
            self._error_settings_btn.set_visible(bool(show_settings_link))
            self._error_banner.set_visible(True)
        else:
            self._error_banner.set_visible(False)

    def set_answer(self, question: str, answer: RadioAiAnswer) -> None:
        self._last_question = (question or "").strip()
        self._last_answer = answer
        self._last_widget = None
        self.set_error(None)
        self._rebuild_answer()

    def set_widget_answer(self, question: str, widget: Gtk.Widget) -> None:
        """Shows a ready-made answer body (programme & schedule card) under the question."""
        self._last_question = (question or "").strip()
        self._last_answer = None
        self._last_widget = widget
        self._streaming_results = []
        self.set_error(None)
        self._rebuild_answer()

    def set_streaming_results(self, items: list[StreamingItem]) -> None:
        self._streaming_results = list(items)
        self._rebuild_answer()

    def dispose_timers(self) -> None:
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0

    # --- Internal UI builders & handlers ---

    def _grab_entry_focus(self) -> bool:
        self._entry.grab_focus()
        return False

    def _close_token_hint(self, *, forever: bool) -> None:
        self._token_hint_closed_session = True
        if forever:
            self._token_hint_enabled = False
        self._on_dismiss_token_hint(forever)
        self._sync_helper_ui()

    def _set_category(self, cat: str) -> None:
        if cat not in VIEW_CATEGORIES:
            return
        self._category = cat
        self._sync_category_ui()
        self._sync_privacy_ui()
        self._entry.grab_focus()

    def _sync_category_ui(self) -> None:
        for cid, btn in self._cat_btns.items():
            if cid == self._category:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        spec = next((s for s in CATEGORY_SPECS if s[0] == self._category), CATEGORY_SPECS[0])
        self._cat_title_lbl.set_text(f"{spec[1]} {_(spec[2])}")
        self._cat_desc_lbl.set_text(
            f"{_category_description(self._category)} {_('Only Ask or Enter sends the question.')}"
        )
        self._entry.set_placeholder_text(_category_placeholder(self._category))
        self._rebuild_examples()
        if not self._running and hasattr(self, "_helper_pill"):
            self._sync_helper_ui()
        if hasattr(self, "_typed_only_chk"):
            self._sync_privacy_ui()

    def _rebuild_examples(self) -> None:
        child = self._examples_flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._examples_flow.remove(child)
            child = nxt
        self._example_btns.clear()

        for ex_text in _category_examples(self._category, self._context):
            btn = Gtk.Button()
            lbl = Gtk.Label(label=ex_text)
            lbl.set_use_markup(False)
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_max_width_chars(44)
            btn.set_child(lbl)
            btn.add_css_class("erm-chip")
            btn.set_focus_on_click(False)
            btn.set_tooltip_text(ex_text)
            btn.set_sensitive(not self._running)
            btn.connect("clicked", lambda _b, t=ex_text: self._fill_example(t))
            self._example_btns.append(btn)
            self._examples_flow.append(btn)

    def _fill_example(self, text: str) -> None:
        if self._running:
            return
        self._entry.set_text(text)
        self._entry.set_position(-1)
        self._entry.grab_focus()

    def _on_helper_dd_selected(self, dd: Gtk.DropDown, _pspec) -> None:
        if self._syncing_helper_dd:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(self._helper_dd_ids):
            chosen = self._helper_dd_ids[idx]
            if chosen != self._selected_helper_id:
                self._selected_helper_id = chosen
                GLib.idle_add(self._emit_select_helper, chosen)

    def _emit_select_helper(self, helper_id: str) -> bool:
        self._on_select_helper(helper_id)
        return False

    def _sync_helper_dropdown(self) -> None:
        self._syncing_helper_dd = True
        try:
            ids: list[str] = [""]
            auto_lbl = _("Automatic")
            if self._active_helper is not None and not self._selected_helper_id:
                aname = str(self._active_helper.get("name") or self._active_helper.get("id") or "")
                if aname:
                    auto_lbl = f"{_('Automatic')} ({aname})"
            labels: list[str] = [auto_lbl]

            for h in selectable_helpers(self._all_helpers):
                hid = str(h.get("id") or "").strip()
                name = str(h.get("name") or hid)
                tag = helper_tag(h)
                ids.append(hid)
                labels.append(f"{name} ({tag})")

            saved = self._selected_helper_id
            if saved and saved not in ids:
                ids.append(saved)
                labels.append(f"{saved} ({_('Not found')})")

            self._helper_dd_ids = ids
            sig = (tuple(ids), tuple(labels))
            if sig != self._helper_dd_sig:
                self._helper_dd_sig = sig
                self._helper_dd.set_model(Gtk.StringList.new(labels))
            target_idx = ids.index(saved) if saved in ids else 0
            if self._helper_dd.get_selected() != target_idx:
                self._helper_dd.set_selected(target_idx)
            self._helper_dd.set_sensitive(not self._running)
            self._refresh_helpers_btn.set_sensitive(not self._running and not self._helpers_loading)
        finally:
            self._syncing_helper_dd = False

    def _sync_privacy_ui(self) -> None:
        self._syncing_privacy = True
        try:
            if self._typed_only_chk.get_active() != self._typed_only:
                self._typed_only_chk.set_active(self._typed_only)
            # favorites only ever go to the helper the user approved for them (app._effective_share_favorites)
            has_helper = self._active_helper is not None
            fav_ok = has_helper and can_share_favorites(self._active_helper)   # never a model server
            eff_fav = bool(self._share_favorites) and fav_ok
            if self._share_fav_chk.get_active() != eff_fav:
                self._share_fav_chk.set_active(eff_fav)
        finally:
            self._syncing_privacy = False
        show_fav = self._category == "programme" and self._active_helper is not None
        self._share_fav_chk.set_visible(show_fav)
        self._share_fav_chk.set_sensitive(fav_ok and not self._running and not self._typed_only)
        self._share_fav_chk.set_tooltip_text(
            _(SERVER_FAVORITES_NOTE) if has_helper and not fav_ok else _(FAVORITES_CONSENT_HINT))
        self._typed_only_chk.set_sensitive(not self._running)
        if not show_fav or not fav_ok or self._typed_only or self._running:
            self._fav_confirm_banner.set_visible(False)
        summary = format_context_summary(self._context)
        self._context_card.set_visible(bool(summary) and not self._typed_only)

    def _on_typed_only_toggled(self, chk: Gtk.CheckButton) -> None:
        if self._syncing_privacy:
            return
        val = bool(chk.get_active())
        self._typed_only = val
        if val:
            self._fav_confirm_banner.set_visible(False)
        self._sync_privacy_ui()
        if self._on_set_typed_only is not None:
            self._on_set_typed_only(val)

    def _on_share_fav_toggled(self, chk: Gtk.CheckButton) -> None:
        if self._syncing_privacy:
            return
        want = bool(chk.get_active())
        if want:
            # Always ask before enabling sending saved favorites / custom nicknames
            self._syncing_privacy = True
            try:
                chk.set_active(False)
            finally:
                self._syncing_privacy = False
            helper = self._active_helper
            if helper is None or not can_share_favorites(helper):     # never a model server
                return
            self._fav_confirm_title.set_text(_("Send saved favorites to {0}?").format(destination(helper)))
            self._fav_confirm_body.set_text(favorites_consent_text(helper))
            self._fav_confirm_banner.set_visible(True)
            return
        self._fav_confirm_banner.set_visible(False)
        self._share_favorites = False
        if self._on_set_share_favorites is not None:
            self._on_set_share_favorites(False)

    def _on_fav_confirm_cancel(self) -> None:
        self._fav_confirm_banner.set_visible(False)
        self._share_favorites = False
        self._sync_privacy_ui()

    def _on_fav_confirm_accept(self) -> None:
        self._fav_confirm_banner.set_visible(False)
        if self._active_helper is None or not can_share_favorites(self._active_helper):
            return
        self._share_favorites = True
        self._sync_privacy_ui()
        if self._on_set_share_favorites is not None:
            self._on_set_share_favorites(True)

    def _sync_helper_ui(self) -> None:
        helper = self._active_helper
        if self._helpers_loading and helper is None:
            self._helper_pill.set_text(_("Checking AI helpers…"))
            self._helper_pill.remove_css_class("warn")
            self._token_banner.set_visible(False)
            self._dest_card.set_visible(False)
            if not self._running:
                self._composer_hint.set_text(_("Scanning installed AI agents and model servers…"))
            return

        if helper is None:
            self._dest_card.set_visible(False)     # nothing is sent (Programme & schedule: built-in rules)
            self._token_banner.set_visible(False)
            self._helper_pill.add_css_class("warn")
            offline = (offline_choice_text(self._selected_helper_id, self._all_helpers)
                       if self._selected_helper_id else None)
            if offline:
                self._helper_pill.set_text(f"⚠ {_('Chosen helper not ready')}")
                if not self._running:
                    self._composer_hint.set_text(offline)
                return
            self._helper_pill.set_text(f"⚠ {_('No AI helper ready')}")
            if not self._running:
                if self._category == "programme":
                    self._composer_hint.set_text(_("No AI helper: requests are understood with built-in rules."))
                else:
                    self._composer_hint.set_text(
                        _("Sign in to an AI agent or start llama-server, LM Studio or Ollama in Settings › AI.")
                    )
            return

        name = destination(helper, address=False)
        where = destination(helper)
        self._helper_pill.remove_css_class("warn")
        self._helper_pill.set_text(f"✨ {name}")

        # Where the question goes + the forwarding warning: always shown before a send (not dismissible)
        self._dest_lbl.set_text(_("Your question is sent to {0}").format(where))
        self._forward_lbl.set_text(forwarding_warning(helper))
        self._dest_card.set_visible(True)

        # Token hint banner: an AI agent's plan limits / tokens only (hidden when ai_token_hint == False)
        show_hint = (
            self._token_hint_enabled
            and not self._token_hint_closed_session
            and is_agent_helper(helper)
        )
        if show_hint:
            self._token_title.set_text(_("Uses the tokens of {0}").format(name))
            self._token_sub.set_text(_(AGENT_TOKEN_HINT))
        self._token_banner.set_visible(show_hint)

        if not self._running:
            self._composer_hint.set_text(_("Sends to {0} · Never fabricates audio URLs.").format(where))

    def _sync_running_ui(self) -> None:
        running = self._running
        self._progress.set_visible(running)
        self._status_spinner.set_visible(running)
        if running:
            self._status_spinner.start()
            if not self._pulse_id:
                self._pulse_id = GLib.timeout_add(120, self._on_pulse_tick)
            if self._cancelling:
                self._ask_btn.set_label(_("Cancelling…"))
                self._ask_btn.set_sensitive(False)
                self._composer_hint.set_text(_("Cancelling…"))
            else:
                self._ask_btn.set_label(f"✕ {_('Cancel')}")
                self._ask_btn.set_sensitive(True)
                self._composer_hint.set_text(_("Asking the AI…"))
            self._ask_btn.remove_css_class("accent")
            self._ask_btn.add_css_class("retry")
        else:
            self._status_spinner.stop()
            if self._pulse_id:
                GLib.source_remove(self._pulse_id)
                self._pulse_id = 0
            self._ask_btn.set_label(f"✨ {_('Ask')}")
            self._ask_btn.set_sensitive(True)
            self._ask_btn.remove_css_class("retry")
            self._ask_btn.add_css_class("accent")
            self._sync_helper_ui()

        self._entry.set_sensitive(not running)
        self._clear_btn.set_sensitive(not running)
        self._helper_dd.set_sensitive(not running)
        self._refresh_helpers_btn.set_sensitive(not running and not self._helpers_loading)
        self._sync_privacy_ui()
        for btn in self._example_btns:
            btn.set_sensitive(not running)

    def _on_pulse_tick(self) -> bool:
        if not self._running:
            self._pulse_id = 0
            self._progress.set_visible(False)
            return False
        self._progress.pulse()
        return True

    def _on_ask_or_cancel(self) -> None:
        if self._running:
            self._on_cancel()
        else:
            self._submit()

    def _submit(self) -> None:
        if self._running:
            return
        prompt = self._entry.get_text().strip()
        if not prompt:
            return
        self._on_ask(self._category, prompt)

    def _clear_all(self) -> None:
        if self._running:
            return
        self._entry.set_text("")
        self._last_question = ""
        self._last_widget = None
        self._last_answer = None
        self._streaming_results = []
        self.set_error(None)
        self._rebuild_answer()
        self._entry.grab_focus()

    def _rebuild_answer(self) -> None:
        child = self._answer_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._answer_box.remove(child)
            child = nxt

        ans = self._last_answer
        if ans is None and self._last_widget is not None:
            self._answer_box.append(self._widget_card())
            self._append_streaming_results_card()
            self._answer_box.set_visible(True)
            return
        if ans is None:
            if self._streaming_results:
                self._append_streaming_results_card()
                self._answer_box.set_visible(True)
            else:
                self._answer_box.set_visible(False)
            return

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("erm-ask-answer")

        # Card header: question + Copy answer + Clear
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_lbl = Gtk.Label(label="")
        q_lbl.set_use_markup(False)
        q_lbl.set_text(f"✨ {self._last_question or _('Ask AI')}")
        q_lbl.add_css_class("erm-station-name")
        q_lbl.set_xalign(0.0)
        q_lbl.set_hexpand(True)
        q_lbl.set_wrap(True)
        head.append(q_lbl)

        display_text = (ans.text or "")[:MAX_ANSWER_CHARS]
        if display_text:
            copy_btn = Gtk.Button(label=_("Copy answer"))
            copy_btn.add_css_class("erm-btn")
            copy_btn.set_focus_on_click(False)
            copy_btn.connect("clicked", lambda _b, t=display_text: self._on_copy_answer(t))
            head.append(copy_btn)

        clr_btn = Gtk.Button(label="✕")
        clr_btn.add_css_class("erm-collapse-btn")
        clr_btn.set_focus_on_click(False)
        clr_btn.set_tooltip_text(_("Clear"))
        clr_btn.connect("clicked", lambda _b: self._clear_answer_only())
        head.append(clr_btn)
        card.append(head)

        # Plain-text answer body (strictly use_markup=False, selectable, wrapped)
        body_lbl = Gtk.Label(label="")
        body_lbl.set_use_markup(False)
        body_lbl.set_text(display_text or _("Suggested actions:"))
        body_lbl.set_selectable(True)
        body_lbl.set_wrap(True)
        body_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body_lbl.set_xalign(0.0)
        card.append(body_lbl)

        # Clickable Action Chips (Topic Searches + Station Filters)
        if ans.topic_searches or ans.station_filters:
            act_hdr = Gtk.Label(label=_("QUICK ACTIONS"))
            act_hdr.add_css_class("erm-section-title")
            act_hdr.set_xalign(0.0)
            act_hdr.set_margin_top(4)
            card.append(act_hdr)

            chips = Gtk.FlowBox()
            chips.set_selection_mode(Gtk.SelectionMode.NONE)
            chips.set_homogeneous(False)
            chips.set_row_spacing(6)
            chips.set_column_spacing(6)
            chips.set_max_children_per_line(4)

            for ts in ans.topic_searches:
                tip_parts = [ts.query]
                if ts.language:
                    tip_parts.append(ts.language.upper())
                if ts.broadcaster:
                    tip_parts.append(ts.broadcaster)
                btn = Gtk.Button()
                lbl = Gtk.Label(label="")
                lbl.set_use_markup(False)
                lbl.set_text(f"🔍 {ts.label}")
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_max_width_chars(36)
                btn.set_child(lbl)
                btn.add_css_class("erm-ask-action-chip")
                btn.set_focus_on_click(False)
                btn.set_tooltip_text(f"{_('Run Topic Search')}: {' · '.join(tip_parts)}")
                btn.connect("clicked", lambda _b, a=ts: self._on_run_topic_search(a))
                chips.append(btn)

            for sf in ans.station_filters:
                tip_parts: list[str] = []
                if sf.query:
                    tip_parts.append(sf.query)
                if sf.category != "all" and sf.category in CATEGORY_BY_ID:
                    tip_parts.append(_(CATEGORY_BY_ID[sf.category].label_key))
                if sf.hd_only:
                    tip_parts.append("HD")
                btn = Gtk.Button()
                lbl = Gtk.Label(label="")
                lbl.set_use_markup(False)
                lbl.set_text(f"🌍 {sf.label}")
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_max_width_chars(36)
                btn.set_child(lbl)
                btn.add_css_class("erm-ask-action-chip")
                btn.set_focus_on_click(False)
                btn.set_tooltip_text(f"{_('Filter stations')}: {' · '.join(tip_parts)}")
                btn.connect("clicked", lambda _b, a=sf: self._on_apply_station_filter(a))
                chips.append(btn)

            card.append(chips)

        if ans.playlist_actions and self._on_apply_playlist_action is not None:
            pl_hdr = Gtk.Label(label=_("PLAYLIST ACTIONS"))
            pl_hdr.add_css_class("erm-section-title")
            pl_hdr.set_xalign(0.0)
            pl_hdr.set_margin_top(4)
            card.append(pl_hdr)
            for act in ans.playlist_actions:
                arow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                arow.add_css_class("erm-station-row")
                albl = Gtk.Label(label="")
                albl.set_use_markup(False)
                albl.set_text(act.label)
                albl.set_xalign(0.0)
                albl.set_hexpand(True)
                albl.set_ellipsize(Pango.EllipsizeMode.END)
                arow.append(albl)
                btn_label = (
                    _("Review & Build")
                    if act.action == "create"
                    else (_("Review & Add") if act.action == "add_items" else _("Apply"))
                )
                apply_btn = Gtk.Button(label=btn_label)
                apply_btn.add_css_class("erm-btn")
                apply_btn.add_css_class("accent")
                apply_btn.set_focus_on_click(False)

                def _on_apply(b: Gtk.Button, a: PlaylistAction = act, orig: str = btn_label) -> None:
                    b.set_sensitive(False)

                    def _done(ok: bool, _msg: str) -> None:
                        b.set_label(_("Applied") if ok else orig)
                        b.set_sensitive(not ok)

                    self._on_apply_playlist_action(a, _done)  # type: ignore[misc]

                apply_btn.connect("clicked", _on_apply)
                arow.append(apply_btn)
                card.append(arow)

        self._answer_box.append(card)
        self._append_streaming_results_card()
        self._answer_box.set_visible(True)

    def _append_streaming_results_card(self) -> None:
        if not self._streaming_results:
            return
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("erm-ask-answer")
        hdr = Gtk.Label(label=_("MUSIC SERVICES"))
        hdr.add_css_class("erm-section-title")
        hdr.set_xalign(0.0)
        card.append(hdr)
        for item in self._streaming_results:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.add_css_class("erm-station-row")
            meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            meta.set_hexpand(True)
            t_lbl = Gtk.Label(label=item.title)
            t_lbl.set_use_markup(False)
            t_lbl.add_css_class("erm-station-name")
            t_lbl.set_xalign(0.0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(t_lbl)
            prov = item.provider.replace("_", " ").title()
            sub_txt = " · ".join(p for p in (prov, item.kind, item.subtitle) if p)
            s_lbl = Gtk.Label(label=sub_txt)
            s_lbl.set_use_markup(False)
            s_lbl.add_css_class("erm-station-meta")
            s_lbl.set_xalign(0.0)
            s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(s_lbl)
            row.append(meta)

            play_btn = Gtk.Button(label="▶")
            play_btn.add_css_class("erm-btn")
            play_btn.set_focus_on_click(False)
            play_btn.set_tooltip_text(_("Play"))
            play_btn.connect(
                "clicked",
                lambda _b, it=item: self._on_play_streaming(it) if self._on_play_streaming is not None else None,
            )
            row.append(play_btn)

            is_fav = bool(self._is_streaming_fav(item)) if self._is_streaming_fav is not None else False
            fav_btn = Gtk.Button(label="★" if is_fav else "☆")
            fav_btn.add_css_class("erm-btn")
            fav_btn.set_focus_on_click(False)
            fav_btn.set_tooltip_text(_("Favorite"))
            fav_btn.connect("clicked", lambda b, it=item: self._on_streaming_fav_btn(b, it))
            row.append(fav_btn)

            if self._on_add_streaming_to_playlist is not None:
                pl_btn = Gtk.Button(label="+PL")
                pl_btn.add_css_class("erm-btn")
                pl_btn.set_focus_on_click(False)
                pl_btn.set_tooltip_text(_("Add to playlist"))
                pl_btn.connect(
                    "clicked",
                    lambda _b, it=item: self._on_add_streaming_to_playlist(it) if self._on_add_streaming_to_playlist is not None else None,
                )
                row.append(pl_btn)

            sched_btn = Gtk.Button(label="⏰")
            sched_btn.add_css_class("erm-btn")
            sched_btn.set_focus_on_click(False)
            sched_btn.set_tooltip_text(_("Schedule"))
            sched_btn.connect(
                "clicked",
                lambda _b, it=item: self._on_schedule_streaming(it) if self._on_schedule_streaming is not None else None,
            )
            row.append(sched_btn)
            card.append(row)
        self._answer_box.append(card)

    def _on_streaming_fav_btn(self, btn: Gtk.Button, item: StreamingItem) -> None:
        if self._on_toggle_fav_streaming is not None:
            now_fav = bool(self._on_toggle_fav_streaming(item))
            btn.set_label("★" if now_fav else "☆")

    def _widget_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("erm-ask-answer")
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_lbl = Gtk.Label(label="")
        q_lbl.set_use_markup(False)
        q_lbl.set_text(f"📅 {self._last_question or _('Programme & schedule')}")
        q_lbl.add_css_class("erm-station-name")
        q_lbl.set_xalign(0.0)
        q_lbl.set_hexpand(True)
        q_lbl.set_wrap(True)
        head.append(q_lbl)
        clr_btn = Gtk.Button(label="✕")
        clr_btn.add_css_class("erm-collapse-btn")
        clr_btn.set_focus_on_click(False)
        clr_btn.set_tooltip_text(_("Clear"))
        clr_btn.connect("clicked", lambda _b: self._clear_answer_only())
        head.append(clr_btn)
        card.append(head)
        widget = self._last_widget
        parent = widget.get_parent() if widget is not None else None
        if parent is not None:
            parent.remove(widget)
        if widget is not None:
            card.append(widget)
        return card

    def _clear_answer_only(self) -> None:
        self._last_widget = None
        self._last_answer = None
        self._streaming_results = []
        self._last_question = ""
        self._rebuild_answer()
