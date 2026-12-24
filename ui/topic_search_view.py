"""GTK 4 Topic Search workspace for national & international public radio archives and podcasts."""

from __future__ import annotations

import datetime as _dt
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.i18n import _
from radio.planned_topics import PlannedTopicSearchResult
from radio.podcasts import PlannedPodcastItem
from radio.programme_ai import ProgrammeHit
from radio.topic_search import (
    BROADCASTER_OPTIONS,
    AudioContribution,
    TopicSearchQuery,
    TopicSearchResult,
    format_duration,
    format_short_date,
    is_safe_https_url,
)

from .input_guard import guard_text_field

DEBOUNCE_MS = 400
SUGGESTION_TOPICS: tuple[str, ...] = (
    "Klima",
    "KI",
    "Wissenschaft",
    "Science",
    "Europe",
    "Jazz",
)


class TopicSearchView(Gtk.Box):
    """Modular Topic Search view shown under the Topics tab (Ctrl+9)."""

    def __init__(
        self,
        *,
        on_search: Callable[[TopicSearchQuery, bool], None],
        on_play: Callable[[AudioContribution], None],
        on_toggle_queue: Callable[[AudioContribution], None],
        on_open_website: Callable[[str], None],
        on_cancel: Callable[[], None] | None = None,
        on_ask_ai: Callable[[str], None] | None = None,
        on_add_to_playlist: Callable[[AudioContribution], None] | None = None,
        on_planned_search: Callable[[TopicSearchQuery], None] | None = None,
        on_schedule_hit: Callable[[ProgrammeHit], None] | None = None,
        on_subscribe_podcast: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("erm-topic-view")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_margin_top(12)
        self.set_margin_bottom(10)
        self.set_margin_start(14)
        self.set_margin_end(14)

        self._on_search = on_search
        self._on_play = on_play
        self._on_toggle_queue = on_toggle_queue
        self._on_open_website = on_open_website
        self._on_cancel = on_cancel
        self._on_ask_ai = on_ask_ai
        self._on_add_to_playlist = on_add_to_playlist
        self._on_planned_search = on_planned_search
        self._on_schedule_hit = on_schedule_hit
        self._on_subscribe_podcast = on_subscribe_podcast

        self._language = ""
        self._broadcaster = ""
        self._sort_mode = "relevance"
        self._planned_mode = False
        self._debounce_id = 0
        self._suppress_change = False
        self._last_submitted_key = ""
        self._loading = False
        self._has_searched = False
        self._last_result: TopicSearchResult = TopicSearchResult()
        self._last_planned_result: PlannedTopicSearchResult = PlannedTopicSearchResult(
            radio_hits=[], podcast_hits=[]
        )
        self._queue_ids: set[str] = set()
        self._active_id: str | None = None
        self._active_playing = False

        self._lang_btns: dict[str, Gtk.Button] = {}
        self._bc_btns: dict[str, Gtk.Button] = {}

        # 1. Search header row
        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._entry = Gtk.SearchEntry()
        self._entry.add_css_class("erm-search")
        self._entry.set_placeholder_text(
            _("Search topics across ARD, Dlf, BBC, NPR, ORF, SRF, Radio France, CBC & Podcasts…")
        )
        self._entry.set_hexpand(True)
        self._entry.connect("search-changed", self._on_entry_changed)
        self._entry.connect("activate", lambda _e: self._submit_search(bypass_cache=False))
        guard_text_field(self._entry, max_length=160)
        search_row.append(self._entry)

        self._search_btn = Gtk.Button(label=_("Search"))
        self._search_btn.add_css_class("erm-btn")
        self._search_btn.add_css_class("accent")
        self._search_btn.set_focus_on_click(False)
        self._search_btn.connect("clicked", lambda _b: self._submit_search(bypass_cache=False))
        search_row.append(self._search_btn)

        self._clear_btn = Gtk.Button(label=_("Clear"))
        self._clear_btn.add_css_class("erm-btn")
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.connect("clicked", lambda _b: self._clear_all())
        search_row.append(self._clear_btn)

        self._ask_ai_btn: Gtk.Button | None = None
        if on_ask_ai is not None:
            ai_btn = Gtk.Button(label=f"✨ {_('Ask AI')}")
            ai_btn.add_css_class("erm-btn")
            ai_btn.set_focus_on_click(False)
            ai_btn.set_tooltip_text(_("Ask AI for themes"))
            ai_btn.set_visible(False)
            ai_btn.connect("clicked", lambda _b: on_ask_ai(self._entry.get_text().strip()))
            self._ask_ai_btn = ai_btn
            search_row.append(ai_btn)
        self.append(search_row)

        # 2. Compact filter bar: Language chips + Sort segmented bar (horizontally scrollable on narrow panes)
        top_filters_scroll = Gtk.ScrolledWindow()
        top_filters_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        top_filters = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        lang_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        lang_lbl = Gtk.Label(label=_("Language"))
        lang_lbl.add_css_class("erm-section-title")
        lang_lbl.set_margin_end(4)
        lang_box.append(lang_lbl)

        for code, label in (("", _("All")), ("de", "DE"), ("en", "EN"), ("fr", "FR")):
            btn = Gtk.Button(label=label)
            btn.add_css_class("erm-chip")
            if code == self._language:
                btn.add_css_class("active")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, c=code: self._set_language(c))
            self._lang_btns[code] = btn
            lang_box.append(btn)
        top_filters.append(lang_box)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        top_filters.append(spacer)

        # Result count pill
        self._meta_lbl = Gtk.Label(label="")
        self._meta_lbl.add_css_class("erm-station-meta")
        self._meta_lbl.set_valign(Gtk.Align.CENTER)
        top_filters.append(self._meta_lbl)

        # Mode segmented control (On-demand | Planned)
        mode_seg = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        mode_seg.add_css_class("erm-seg-bar")
        self._ondemand_btn = Gtk.Button(label=_("On-demand"))
        self._ondemand_btn.add_css_class("erm-seg-btn")
        self._ondemand_btn.add_css_class("active")
        self._ondemand_btn.set_focus_on_click(False)
        self._ondemand_btn.connect("clicked", lambda _b: self._set_planned_mode(False))
        mode_seg.append(self._ondemand_btn)

        self._planned_btn = Gtk.Button(label=_("Planned"))
        self._planned_btn.add_css_class("erm-seg-btn")
        self._planned_btn.set_focus_on_click(False)
        self._planned_btn.connect("clicked", lambda _b: self._set_planned_mode(True))
        mode_seg.append(self._planned_btn)
        top_filters.append(mode_seg)

        # Sort segmented control
        sort_seg = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        sort_seg.add_css_class("erm-seg-bar")
        self._sort_seg = sort_seg
        self._rel_btn = Gtk.Button(label=_("Relevance"))
        self._rel_btn.add_css_class("erm-seg-btn")
        self._rel_btn.add_css_class("active")
        self._rel_btn.set_focus_on_click(False)
        self._rel_btn.connect("clicked", lambda _b: self._set_sort("relevance"))
        sort_seg.append(self._rel_btn)

        self._new_btn = Gtk.Button(label=_("Newest"))
        self._new_btn.add_css_class("erm-seg-btn")
        self._new_btn.set_focus_on_click(False)
        self._new_btn.connect("clicked", lambda _b: self._set_sort("newest"))
        sort_seg.append(self._new_btn)
        top_filters.append(sort_seg)
        top_filters_scroll.set_child(top_filters)
        self.append(top_filters_scroll)

        # 3. Broadcaster chip row (horizontally scrollable)
        bc_scroll = Gtk.ScrolledWindow()
        bc_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        bc_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        for bc in BROADCASTER_OPTIONS:
            lbl = _("All") if bc == "" else (_("Podcasts") if bc == "Podcasts" else bc)
            btn = Gtk.Button(label=lbl)
            btn.add_css_class("erm-chip")
            if bc == self._broadcaster:
                btn.add_css_class("active")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, b=bc: self._set_broadcaster(b))
            self._bc_btns[bc] = btn
            bc_box.append(btn)
        bc_scroll.set_child(bc_box)
        self.append(bc_scroll)

        # 4. Dismissible partial-error / geo-block / timeout banner
        self._error_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._error_banner.add_css_class("erm-topic-banner")
        self._error_banner.set_visible(False)

        self._error_lbl = Gtk.Label(label="")
        self._error_lbl.add_css_class("erm-err-text")
        self._error_lbl.set_xalign(0.0)
        self._error_lbl.set_hexpand(True)
        self._error_lbl.set_wrap(True)
        self._error_banner.append(self._error_lbl)

        retry_btn = Gtk.Button(label=_("Retry"))
        retry_btn.add_css_class("erm-btn")
        retry_btn.set_focus_on_click(False)
        retry_btn.connect("clicked", lambda _b: self._submit_search(bypass_cache=True))
        self._error_banner.append(retry_btn)

        dismiss_btn = Gtk.Button(label="✕")
        dismiss_btn.add_css_class("erm-collapse-btn")
        dismiss_btn.set_focus_on_click(False)
        dismiss_btn.set_tooltip_text(_("Dismiss"))
        dismiss_btn.connect("clicked", lambda _b: self._error_banner.set_visible(False))
        self._error_banner.append(dismiss_btn)
        self.append(self._error_banner)

        # 5. Loading bar
        self._loading_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._loading_box.set_halign(Gtk.Align.CENTER)
        self._loading_box.set_margin_top(24)
        self._loading_box.set_visible(False)
        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(18, 18)
        self._loading_box.append(self._spinner)
        loading_lbl = Gtk.Label(label=_("Searching radio archives & podcasts…"))
        loading_lbl.add_css_class("erm-station-meta")
        self._loading_box.append(loading_lbl)
        self.append(self._loading_box)

        # 6. Scrollable results / empty-prompt container
        self._scroller = Gtk.ScrolledWindow()
        self._scroller.set_vexpand(True)
        self._scroller.set_hexpand(True)
        self._scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._results_box.set_margin_bottom(12)
        self._scroller.set_child(self._results_box)
        self.append(self._scroller)

        self._rebuild_results()

    # --- Public API ---

    def set_ai_enabled(self, enabled: bool) -> None:
        if self._ask_ai_btn is not None:
            self._ask_ai_btn.set_visible(bool(enabled))

    def run_search(
        self,
        query: str,
        *,
        language: str = "",
        broadcaster: str = "",
        planned: bool = False,
    ) -> None:
        """Apply filters and trigger a real Topic Search (used by Ask AI action chips)."""
        clean_q = (query or "").strip()[:160]
        if not clean_q:
            return
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        self._language = language if language in self._lang_btns else ""
        self._broadcaster = broadcaster if broadcaster in self._bc_btns else ""
        self._planned_mode = bool(planned)
        self._sync_filter_chips()
        self._suppress_change = True
        self._entry.set_text(clean_q)
        self._entry.set_position(-1)
        self._suppress_change = False
        self._submit_search(bypass_cache=False)

    def current_query(self) -> TopicSearchQuery:
        return TopicSearchQuery(
            query=self._entry.get_text().strip(),
            language=self._language,
            broadcaster=self._broadcaster,
            sort_mode=self._sort_mode,
            limit=30,
        )

    def focus_search(self) -> None:
        self._entry.grab_focus()

    def has_search_focus(self) -> bool:
        return self._entry.has_focus() or (self._entry.get_focus_child() is not None)

    def clear_search_or_unfocus(self) -> bool:
        if not self.has_search_focus():
            return False
        if self._entry.get_text():
            self._entry.set_text("")
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            root.set_focus(None)
        return True

    def set_loading(self, loading: bool) -> None:
        self._loading = bool(loading)
        self._loading_box.set_visible(self._loading)
        if self._loading:
            self._spinner.start()
            self._scroller.set_visible(False)
        else:
            self._spinner.stop()
            self._scroller.set_visible(True)

    def set_results(self, result: TopicSearchResult, query_text: str) -> None:
        self._has_searched = bool(query_text.strip())
        self._last_result = result
        self.set_loading(False)

        if result.errors:
            joined = " · ".join(result.errors[:3])
            if len(result.errors) > 3:
                joined += f" (+{len(result.errors) - 3})"
            self._error_lbl.set_text(joined)
            self._error_banner.set_visible(True)
        else:
            self._error_banner.set_visible(False)

        if self._has_searched:
            count_txt = _("{0} results").format(len(result.items))
            if result.from_cache:
                count_txt = f"{count_txt} · {_('cached')}"
            self._meta_lbl.set_text(count_txt)
        else:
            self._meta_lbl.set_text("")

        self._rebuild_results()

    def set_planned_results(self, result: PlannedTopicSearchResult, query_text: str) -> None:
        self._has_searched = bool(query_text.strip())
        self._last_planned_result = result
        self.set_loading(False)
        warns: list[str] = []
        if result.radio_incomplete:
            warns.append(_("Some radio guides could not be loaded."))
        if result.podcast_had_error:
            warns.append(_("Some podcast feeds could not be reached."))
        if warns:
            self._error_lbl.set_text(" · ".join(warns))
            self._error_banner.set_visible(True)
        else:
            self._error_banner.set_visible(False)
        if self._has_searched:
            total = len(result.radio_hits) + len(result.podcast_hits)
            self._meta_lbl.set_text(_("{0} results").format(total))
        else:
            self._meta_lbl.set_text("")
        self._rebuild_results()

    def set_queue_ids(self, queue_ids: set[str]) -> None:
        if queue_ids == self._queue_ids:
            return
        self._queue_ids = set(queue_ids)
        if self._has_searched and self._last_result.items:
            self._rebuild_results()

    def set_active_contribution(self, contrib_id: str | None, *, is_playing: bool) -> None:
        if contrib_id == self._active_id and is_playing == self._active_playing:
            return
        self._active_id = contrib_id
        self._active_playing = is_playing
        if self._has_searched and self._last_result.items:
            self._rebuild_results()

    # --- Internal event handlers ---

    def _on_entry_changed(self, _entry: Gtk.SearchEntry) -> None:
        if self._suppress_change:
            return
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        self._has_searched = False
        text = self._entry.get_text().strip()
        if not text:
            self._last_submitted_key = ""
            if self._on_cancel is not None:
                self._on_cancel()
            self._has_searched = False
            self._last_result = TopicSearchResult()
            self._error_banner.set_visible(False)
            self._meta_lbl.set_text("")
            self.set_loading(False)
            self._rebuild_results()
            return
        if not self._planned_mode and len(text) >= 2:
            self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._on_debounce_fire)

    def _on_debounce_fire(self) -> bool:
        self._debounce_id = 0
        self._submit_search(bypass_cache=False)
        return False

    def _submit_search(self, *, bypass_cache: bool) -> None:
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        q = self.current_query()
        if not q.query:
            return
        key = f"{'planned' if self._planned_mode else 'ondemand'}|{q.cache_key()}"
        if not bypass_cache and self._loading and key == self._last_submitted_key:
            return
        self._last_submitted_key = key
        if self._planned_mode and self._on_planned_search is not None:
            self._on_planned_search(q)
        else:
            self._on_search(q, bypass_cache)

    def _clear_all(self) -> None:
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        self._last_submitted_key = ""
        if self._on_cancel is not None:
            self._on_cancel()
        self._suppress_change = True
        self._entry.set_text("")
        self._suppress_change = False
        self._language = ""
        self._broadcaster = ""
        self._sort_mode = "relevance"
        self._sync_filter_chips()
        self._has_searched = False
        self._last_result = TopicSearchResult()
        self._error_banner.set_visible(False)
        self._meta_lbl.set_text("")
        self.set_loading(False)
        self._rebuild_results()

    def _set_language(self, lang: str) -> None:
        if lang == self._language:
            return
        self._language = lang
        self._sync_filter_chips()
        if not self._planned_mode and self._entry.get_text().strip():
            self._submit_search(bypass_cache=False)

    def _set_broadcaster(self, bc: str) -> None:
        if bc == self._broadcaster:
            return
        self._broadcaster = bc
        self._sync_filter_chips()
        if not self._planned_mode and self._entry.get_text().strip():
            self._submit_search(bypass_cache=False)

    def _set_sort(self, mode: str) -> None:
        if mode == self._sort_mode:
            return
        self._sort_mode = mode
        self._sync_filter_chips()
        if not self._planned_mode and self._entry.get_text().strip():
            self._submit_search(bypass_cache=False)

    def _set_planned_mode(self, planned: bool) -> None:
        planned = bool(planned)
        if planned == self._planned_mode:
            return
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        self._planned_mode = planned
        self._has_searched = False
        self._last_submitted_key = ""
        self._sync_filter_chips()
        self._rebuild_results()
        if not self._planned_mode and self._entry.get_text().strip():
            self._submit_search(bypass_cache=False)

    def _sync_filter_chips(self) -> None:
        for code, btn in self._lang_btns.items():
            if code == self._language:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        for bc, btn in self._bc_btns.items():
            if bc == self._broadcaster:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        if self._planned_mode:
            self._planned_btn.add_css_class("active")
            self._ondemand_btn.remove_css_class("active")
            self._sort_seg.set_visible(False)
        else:
            self._ondemand_btn.add_css_class("active")
            self._planned_btn.remove_css_class("active")
            self._sort_seg.set_visible(True)
        if self._sort_mode == "relevance":
            self._rel_btn.add_css_class("active")
            self._new_btn.remove_css_class("active")
        else:
            self._new_btn.add_css_class("active")
            self._rel_btn.remove_css_class("active")

    def _apply_suggestion(self, topic: str) -> None:
        self._suppress_change = True
        self._entry.set_text(topic)
        self._suppress_change = False
        self._submit_search(bypass_cache=False)

    # --- List rendering ---

    def _rebuild_results(self) -> None:
        child = self._results_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._results_box.remove(child)
            child = nxt

        if not self._has_searched:
            self._build_prompt_state()
            return

        if self._planned_mode:
            self._rebuild_planned_results()
            return

        if not self._last_result.items:
            empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            empty.set_halign(Gtk.Align.CENTER)
            empty.set_margin_top(36)
            lbl = Gtk.Label(label=_("No topic contributions found."))
            lbl.add_css_class("erm-title")
            empty.append(lbl)
            hint = Gtk.Label(
                label=_("Try a broader keyword, switch language, or clear the broadcaster filter.")
            )
            hint.add_css_class("erm-station-meta")
            hint.set_wrap(True)
            empty.append(hint)
            self._results_box.append(empty)
            return

        for item in self._last_result.items:
            self._results_box.append(self._build_card(item))

    def _rebuild_planned_results(self) -> None:
        res = self._last_planned_result
        if res.is_empty:
            empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            empty.set_halign(Gtk.Align.CENTER)
            empty.set_margin_top(36)
            lbl = Gtk.Label(label=_("No planned topics found."))
            lbl.add_css_class("erm-title")
            empty.append(lbl)
            hint = Gtk.Label(
                label=_(
                    "Radio guides cover up to 7 days ahead; podcasts rarely publish upcoming episodes in advance."
                )
            )
            hint.add_css_class("erm-station-meta")
            hint.set_wrap(True)
            empty.append(hint)
            self._results_box.append(empty)
            return

        if res.radio_hits:
            hdr = Gtk.Label(label=f"{_('Radio (upcoming)')} ({len(res.radio_hits)})")
            hdr.add_css_class("erm-section-title")
            hdr.set_xalign(0.0)
            self._results_box.append(hdr)
            for hit in res.radio_hits:
                self._results_box.append(self._build_planned_radio_card(hit))

        pod_hdr = Gtk.Label(label=f"{_('Podcasts (where available)')} ({len(res.podcast_hits)})")
        pod_hdr.add_css_class("erm-section-title")
        pod_hdr.set_xalign(0.0)
        pod_hdr.set_margin_top(6)
        self._results_box.append(pod_hdr)
        if not res.podcast_hits:
            note = Gtk.Label(
                label=_(
                    "Podcasts rarely publish upcoming episodes in advance — no live streams, scheduled items, or recent trailers matched this topic."
                )
            )
            note.add_css_class("erm-station-meta")
            note.set_xalign(0.0)
            note.set_wrap(True)
            self._results_box.append(note)
        else:
            for item in res.podcast_hits:
                self._results_box.append(self._build_planned_podcast_card(item))

    def _build_planned_radio_card(self, hit: ProgrammeHit) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("erm-topic-card")
        start_dt = _dt.datetime.fromtimestamp(hit.item.start_utc).astimezone()
        meta_txt = f"{start_dt.strftime('%Y-%m-%d %H:%M')} · {hit.station_name}"
        meta = Gtk.Label(label="")
        meta.set_use_markup(False)
        meta.set_text(meta_txt)
        meta.add_css_class("erm-station-meta")
        meta.set_xalign(0.0)
        card.append(meta)

        title = Gtk.Label(label="")
        title.set_use_markup(False)
        title.set_text(hit.item.title)
        title.add_css_class("erm-title")
        title.set_xalign(0.0)
        title.set_wrap(True)
        card.append(title)

        if hit.item.description:
            desc = Gtk.Label(label="")
            desc.set_use_markup(False)
            desc.set_text(hit.item.description)
            desc.add_css_class("erm-station-meta")
            desc.set_xalign(0.0)
            desc.set_wrap(True)
            desc.set_lines(2)
            desc.set_ellipsize(Pango.EllipsizeMode.END)
            card.append(desc)

        if self._on_schedule_hit is not None and hit.item.start_utc > int(_dt.datetime.now().timestamp()):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            btn = Gtk.Button(label=_("Schedule"))
            btn.add_css_class("erm-btn")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, h=hit: self._on_schedule_hit(h))
            row.append(btn)
            card.append(row)
        return card

    def _build_planned_podcast_card(self, item: PlannedPodcastItem) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("erm-topic-card")
        kind_labels = {
            "live": _("Live now"),
            "pending": _("Upcoming live"),
            "scheduled": _("Scheduled"),
            "trailer": _("Preview / trailer"),
        }
        kind_txt = kind_labels.get(item.kind, item.kind)
        when_txt = format_short_date(item.scheduled_at)
        meta_txt = f"[{kind_txt}] {item.show_title}" + (f" · {when_txt}" if when_txt else "")
        meta = Gtk.Label(label="")
        meta.set_use_markup(False)
        meta.set_text(meta_txt)
        meta.add_css_class("erm-station-meta")
        meta.set_xalign(0.0)
        card.append(meta)

        title = Gtk.Label(label="")
        title.set_use_markup(False)
        title.set_text(item.title)
        title.add_css_class("erm-title")
        title.set_xalign(0.0)
        title.set_wrap(True)
        card.append(title)

        if item.summary:
            desc = Gtk.Label(label="")
            desc.set_use_markup(False)
            desc.set_text(item.summary)
            desc.add_css_class("erm-station-meta")
            desc.set_xalign(0.0)
            desc.set_wrap(True)
            desc.set_lines(2)
            desc.set_ellipsize(Pango.EllipsizeMode.END)
            card.append(desc)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        contrib = item.to_contribution()
        if contrib is not None:
            play_btn = Gtk.Button(label=_("Play"))
            play_btn.add_css_class("erm-btn")
            play_btn.add_css_class("accent")
            play_btn.set_focus_on_click(False)
            play_btn.connect("clicked", lambda _b, c=contrib: self._on_play(c))
            row.append(play_btn)
        if is_safe_https_url(item.web_url):
            open_btn = Gtk.Button(label=_("Open"))
            open_btn.add_css_class("erm-btn")
            open_btn.set_focus_on_click(False)
            open_btn.connect("clicked", lambda _b, u=item.web_url: self._on_open_website(u))
            row.append(open_btn)
        if self._on_subscribe_podcast is not None:
            sub_btn = Gtk.Button(label=_("Subscribe"))
            sub_btn.add_css_class("erm-btn")
            sub_btn.set_focus_on_click(False)
            sub_btn.connect(
                "clicked",
                lambda _b, u=item.feed_url, t=item.show_title: self._on_subscribe_podcast(u, t),
            )
            row.append(sub_btn)
        if row.get_first_child() is not None:
            card.append(row)
        return card

    def _build_prompt_state(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_halign(Gtk.Align.CENTER)
        box.set_margin_top(38)
        box.set_margin_start(20)
        box.set_margin_end(20)

        title = Gtk.Label(label=_("Discover radio stories & on-demand reports"))
        title.add_css_class("erm-title")
        title.set_justify(Gtk.Justification.CENTER)
        box.append(title)

        sub = Gtk.Label(
            label=_(
                "Search across ARD Audiothek, Deutschlandfunk, ORF, SRF, BBC, NPR, Radio France, CBC, and international podcasts."
            )
        )
        sub.add_css_class("erm-station-meta")
        sub.set_wrap(True)
        sub.set_max_width_chars(62)
        sub.set_justify(Gtk.Justification.CENTER)
        box.append(sub)

        sug_lbl = Gtk.Label(label=_("TRY A TOPIC"))
        sug_lbl.add_css_class("erm-section-title")
        sug_lbl.set_margin_top(6)
        box.append(sug_lbl)

        chips = Gtk.FlowBox()
        chips.set_selection_mode(Gtk.SelectionMode.NONE)
        chips.set_homogeneous(False)
        chips.set_row_spacing(6)
        chips.set_column_spacing(6)
        chips.set_max_children_per_line(6)
        chips.set_halign(Gtk.Align.CENTER)
        for topic in SUGGESTION_TOPICS:
            btn = Gtk.Button(label=topic)
            btn.add_css_class("erm-chip")
            btn.set_focus_on_click(False)
            btn.connect("clicked", lambda _b, t=topic: self._apply_suggestion(t))
            chips.append(btn)
        box.append(chips)
        self._results_box.append(box)

    def _build_card(self, item: AudioContribution) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        card.add_css_class("erm-topic-card")
        is_active = self._active_id == item.id
        if is_active:
            card.add_css_class("active")

        # Meta header: [Broadcaster badge]  Show title  ·····  Date · Duration
        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        bc_badge = Gtk.Label(label=item.broadcaster)
        bc_badge.add_css_class("erm-slot-badge")
        bc_badge.set_valign(Gtk.Align.CENTER)
        meta_row.append(bc_badge)

        if item.show_title:
            show_lbl = Gtk.Label(label="")
            show_lbl.set_text(item.show_title)
            show_lbl.add_css_class("erm-station-meta")
            show_lbl.set_xalign(0.0)
            show_lbl.set_hexpand(True)
            show_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_row.append(show_lbl)
        else:
            sp = Gtk.Box()
            sp.set_hexpand(True)
            meta_row.append(sp)

        right_parts: list[str] = []
        date_str = format_short_date(item.published_at)
        if date_str:
            right_parts.append(date_str)
        if item.duration_sec > 0:
            right_parts.append(format_duration(item.duration_sec))
        if right_parts:
            rd_lbl = Gtk.Label(label=" · ".join(right_parts))
            rd_lbl.add_css_class("erm-station-meta")
            meta_row.append(rd_lbl)
        card.append(meta_row)

        # Episode title (clickable to play)
        title_lbl = Gtk.Label(label="")
        title_lbl.set_text(item.title)
        title_lbl.add_css_class("erm-station-name")
        title_lbl.add_css_class("erm-clickable-lbl")
        title_lbl.set_xalign(0.0)
        title_lbl.set_wrap(True)
        title_lbl.set_lines(2)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_lbl.set_cursor_from_name("pointer")
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", lambda _g, _n, _x, _y, c=item: self._on_play(c))
        title_lbl.add_controller(click)
        card.append(title_lbl)

        # 2-line summary
        if item.summary:
            sum_lbl = Gtk.Label(label="")
            sum_lbl.set_text(item.summary)
            sum_lbl.add_css_class("erm-station-meta")
            sum_lbl.set_xalign(0.0)
            sum_lbl.set_wrap(True)
            sum_lbl.set_lines(2)
            sum_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            card.append(sum_lbl)

        # Action row: Play | + Queue / Saved | Open website
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions.set_margin_top(2)

        play_lbl = f"❚❚ {_('Playing')}" if (is_active and self._active_playing) else f"▶ {_('Play')}"
        play_btn = Gtk.Button(label=play_lbl)
        play_btn.add_css_class("erm-btn")
        if is_active and self._active_playing:
            play_btn.add_css_class("playing")
        else:
            play_btn.add_css_class("accent")
        play_btn.set_focus_on_click(False)
        play_btn.connect("clicked", lambda _b, c=item: self._on_play(c))
        actions.append(play_btn)

        in_queue = item.id in self._queue_ids
        queue_btn = Gtk.Button(label=f"✓ {_('Saved')}" if in_queue else f"+ {_('Queue')}")
        queue_btn.add_css_class("erm-btn")
        if in_queue:
            queue_btn.add_css_class("playing")
        queue_btn.set_focus_on_click(False)
        queue_btn.set_tooltip_text(_("Remove from queue") if in_queue else _("Save to queue"))
        queue_btn.connect("clicked", lambda _b, c=item: self._on_toggle_queue(c))
        actions.append(queue_btn)

        if self._on_add_to_playlist is not None:
            pl_btn = Gtk.Button(label=f"+ {_('Playlist')}")
            pl_btn.add_css_class("erm-btn")
            pl_btn.set_focus_on_click(False)
            pl_btn.set_tooltip_text(_("Add to playlist"))
            pl_btn.connect("clicked", lambda _b, c=item: self._on_add_to_playlist(c))  # type: ignore[misc]
            actions.append(pl_btn)

        if is_safe_https_url(item.web_url):
            web_btn = Gtk.Button(label=_("Open website"))
            web_btn.add_css_class("erm-btn")
            web_btn.set_focus_on_click(False)
            web_btn.connect("clicked", lambda _b, u=item.web_url: self._on_open_website(u))
            actions.append(web_btn)

        card.append(actions)
        return card
