"""Main GTK 4 application window for Earth Radio Map."""

from __future__ import annotations

import os
import random
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

try:
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gtk4LayerShell
except (ImportError, ValueError):
    Gtk4LayerShell = None  # type: ignore[assignment]

import pidfile
import screenshots
from radio.ask_ai import (
    can_share_favorites,
    helper_endpoint,
    AskError,
    AskRunner,
    NOT_APPROVED_ERROR,
    PlaylistAction,
    RadioAiAnswer,
    StationFilterAction,
    TopicSearchAction,
    ai_effective,
    ask_radio_ai,
    build_radio_context,
    choose_helper,
    helper_states,
    offline_choice_text,
    run_in_background,
)
from radio.categories import CATEGORIES, category_from_id, normalize_search_text
from radio.continents import CONTINENT_IDS, VIEW_TABS, continent_for_station, view_from_id
from radio.guides import CONTINENTS as GUIDE_CONTINENTS, GuideError, GuideUpdater
from radio.filter_engine import filter_stations, merge_stations, sort_stations
from radio.globe_math import StationCluster
from radio.i18n import _, current_language, set_language
from radio.map_skins import MAP_SKINS, MapSkin, skin_from_id
from radio.mpris import MprisService
from radio.mpv_player import MpvPlayer, PlaybackSnapshot
from radio.playlists import (
    AudioPlaylist,
    AudioPlaylistEntry,
    AudioPlaylistStore,
    PlaylistCommandResult,
    PlaylistUndoToken,
)
from radio.planned_topics import PlannedTopicSearchResult, search_planned_topics
from radio.podcasts import (
    PodcastClient,
    PodcastShow,
    PodcastStore,
    parse_apple_podcast_url,
    podcast_progress_key,
)
from radio import programme_ai
from radio.programme import ProgrammeService
from radio.playlist_io import (
    create_custom_station,
    export_json_file,
    export_m3u_file,
    export_songs_csv,
    import_playlist_file,
    load_maprisma_radio_favorites,
    lookup_song_url,
)
from radio import notify
from radio.radio_browser import RadioBrowserClient, merge_continent
from radio.schedule_text import format_short_when, format_time
from radio.schedules import (
    TIMER_FAILED_QUIT_TEXT,
    TIMER_RETRY_SEC,
    DispatchResult,
    ScheduleEntry,
    ScheduleError,
    ScheduleStore,
    TimerSync,
    installed_exec_path,
    local_zone,
    pending_entries,
    timer_not_armed,
)
from radio.seed_stations import build_seed_stations
from radio.station import RadioStation, is_safe_stream_url
from radio.streaming import (
    AmazonMusicHelper,
    AppleMusicClient,
    MprisBridge,
    SpotifyClient,
    StreamingAuthStore,
    StreamingFavoritesStore,
    StreamingItem,
    search_configured_streaming,
    streaming_placeholder_station,
)
from radio.stores import (
    FavoritesStore,
    HistoryStore,
    LastStationStore,
    SettingsStore,
    SongLogStore,
    TopicQueueStore,
)
from radio.tile_cache import TileFetcher
from radio.topic_search import (
    AudioContribution,
    TopicSearchAggregator,
    TopicSearchQuery,
    TopicSearchResult,
    is_safe_https_url,
)

from .ask_ai_view import AskAiView
from .playlists_panel import show_add_to_playlist_dialog
from .earth_globe import EarthGlobeWidget
from .favorites_panel import MIN_WIDTH as FAVORITES_MIN_WIDTH
from .favorites_panel import FavoritesPanel
from .guides_section import ContinentRow, GuidesSection, continent_name
from .input_guard import guard_text_field
from .now_playing_bar import NowPlayingBar
from .osm_map import OsmMapWidget
from .programme_answer import ProgrammeCardActions, build_card as build_programme_card
from .programme_dialog import STOP_AT_END_KEY, ProgrammeDialog, run_guarded
from .schedule_editor import ScheduleEditor
from .schedule_page import SchedulePage
from .settings_page import SETTINGS_COMPACT_WIDTH, SettingsPage
from .streaming_view import StreamingView
from .responsive import WidthWatcher, make_scroll_strip
from .station_drawer import MIN_WIDTH as DRAWER_MIN_WIDTH
from .station_drawer import StationDrawer
from .station_menu import StationMenuActions, build_station_popover
from .theme import APP_SKINS, ThemeManager
from .topic_search_view import TopicSearchView
from .up_next_panel import UpNextPanel
from .widget_player_view import WidgetPlayerView

APP_ID = "org.omarchy.earthradiomap"
WIDGET_APP_ID = "org.omarchy.earthradiomap.Widget"
OVERLAY_NAMESPACE = "earth-radio-map"
OVERLAY_GAP = 8
OVERLAY_DEFAULT_SIZE = (380, 520)
CENTER_MIN_WIDTH = 240  # the map never gets narrower than this when columns are restored
NOW_BAR_COMPACT_WIDTH = 1000  # below this window width the player bar shows icons instead of labels
SCHEDULE_TICK_SEC = 15      # in-process schedule check (a timer that fires while the app runs is dropped)
SCHEDULED_RETRIES = 3       # stream start retries after resume (network may still be down)
SCHEDULED_RETRY_SEC = 5


class _FixedOverlayCard(Gtk.Widget):
    """Single-child wrapper whose measured size is clamped to its requested (w, h)."""

    def __init__(self, child: Gtk.Widget, width: int = OVERLAY_DEFAULT_SIZE[0], height: int = OVERLAY_DEFAULT_SIZE[1]) -> None:
        super().__init__()
        self._child: Gtk.Widget | None = child
        self._target_w = max(1, int(width))
        self._target_h = max(1, int(height))
        self.set_overflow(Gtk.Overflow.HIDDEN)
        child.set_parent(self)

    def set_target_size(self, width: int, height: int) -> None:
        w = max(1, int(width))
        h = max(1, int(height))
        if w != self._target_w or h != self._target_h:
            self._target_w = w
            self._target_h = h
            self.queue_resize()

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        if self._child is not None:
            self._child.measure(orientation, -1)
        target = self._target_w if orientation == Gtk.Orientation.HORIZONTAL else self._target_h
        return (target, target, -1, -1)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        if self._child is not None:
            self._child.allocate(width, height, baseline, None)

    def do_dispose(self) -> None:
        if self._child is not None:
            self._child.unparent()
            self._child = None
        Gtk.Widget.do_dispose(self)


def _layer_shell_available() -> bool:
    """Return True when Gtk4LayerShell is loaded and supported by the active compositor."""
    if Gtk4LayerShell is None:
        return False
    try:
        return bool(Gtk4LayerShell.is_supported())
    except Exception:
        return False


def parse_anchor_arg(raw: str | None) -> tuple[str, int] | None:
    """Parse '--anchor <edge>:<coord>' (e.g. 'top:840') into (edge, coord) or None."""
    if not isinstance(raw, str) or ":" not in raw:
        return None
    edge, _, coord_str = raw.partition(":")
    edge = edge.strip().lower()
    if edge not in ("top", "bottom", "left", "right"):
        return None
    try:
        coord = int(coord_str.strip())
    except ValueError:
        return None
    if coord < 0 or coord > 16384:
        return None
    return (edge, coord)


def _extract_anchor_from_args(args: list[str] | None) -> tuple[str, int] | None:
    items = list(args or [])
    if "--anchor" in items:
        idx = items.index("--anchor")
        if idx + 1 < len(items):
            return parse_anchor_arg(items[idx + 1])
    return None


def _extract_monitor_from_args(args: list[str] | None) -> str | None:
    items = list(args or [])
    if "--monitor" in items:
        idx = items.index("--monitor")
        if idx + 1 < len(items):
            name = items[idx + 1].strip()
            if name and len(name) <= 64 and all(32 < ord(ch) < 127 for ch in name):
                return name
    return None


def compute_overlay_margins(
    card_w: int,
    card_h: int,
    mon_w: int,
    mon_h: int,
    anchor: tuple[str, int] | None,
    *,
    gap: int = OVERLAY_GAP,
) -> tuple[str, str, int, int, int, int]:
    """Return (halign, valign, margin_start, margin_end, margin_top, margin_bottom)."""
    w = max(1, int(card_w))
    h = max(1, int(card_h))
    mw = max(w + 2 * gap, int(mon_w))
    mh = max(h + 2 * gap, int(mon_h))
    if anchor is None:
        return ("end", "start", 0, gap, gap, 0)
    edge, coord = anchor
    if edge == "top":
        x = max(gap, min(int(coord) - w // 2, mw - w - gap))
        return ("start", "start", x, 0, gap, 0)
    if edge == "bottom":
        x = max(gap, min(int(coord) - w // 2, mw - w - gap))
        return ("start", "end", x, 0, 0, gap)
    if edge == "left":
        y = max(gap, min(int(coord) - h // 2, mh - h - gap))
        return ("start", "start", gap, 0, y, 0)
    if edge == "right":
        y = max(gap, min(int(coord) - h // 2, mh - h - gap))
        return ("end", "start", 0, gap, y, 0)
    return ("end", "start", 0, gap, gap, 0)


def _explicit_default_view(store: SettingsStore) -> str | None:
    """Return the persisted default_view only when explicitly written in settings.json."""
    from radio.paths import read_json_file

    raw = read_json_file(store._path)
    if isinstance(raw, dict):
        val = raw.get("default_view")
        if isinstance(val, str) and val.strip().lower() in ("full", "widget", "small"):
            return val.strip().lower()
    return None


def resolve_app_id(
    initial_args: list[str] | None = None,
    settings_store: SettingsStore | None = None,
) -> tuple[str, bool]:
    """Return (application_id, is_floating_mode) from CLI flags and view settings."""
    args = list(initial_args or [])
    if "--full" in args:
        return APP_ID, False
    if "--widget" in args:
        return WIDGET_APP_ID, True
    if "--view" in args:
        idx = args.index("--view")
        if idx + 1 < len(args):
            v = args[idx + 1].strip().lower()
            if v in ("widget", "small"):
                return WIDGET_APP_ID, True
        return APP_ID, False
    store = settings_store if settings_store is not None else SettingsStore()
    explicit = _explicit_default_view(store)
    if explicit is not None:
        return (WIDGET_APP_ID, True) if explicit in ("widget", "small") else (APP_ID, False)
    if bool(store.get("start_small_view", False)):
        return WIDGET_APP_ID, True
    return APP_ID, False


def _starts_as_widget_view(
    initial_args: list[str] | None = None,
    settings_store: SettingsStore | None = None,
) -> bool:
    """Return True when the initial UI should be the unified Widget Player overlay."""
    args = list(initial_args or [])
    if "--full" in args:
        return False
    if "--widget" in args:
        return True
    if "--view" in args:
        idx = args.index("--view")
        return idx + 1 < len(args) and args[idx + 1].strip().lower() in ("widget", "small")
    store = settings_store if settings_store is not None else SettingsStore()
    explicit = _explicit_default_view(store)
    if explicit is not None:
        return explicit in ("widget", "small")
    return bool(store.get("start_small_view", False))


class EarthRadioApp(Gtk.Application):
    def __init__(self, initial_args: list[str] | None = None) -> None:
        self._initial_args = list(initial_args or [])
        self.settings_store = SettingsStore()
        app_id, _start_floating = resolve_app_id(self._initial_args, self.settings_store)
        self._app_id = app_id
        self._start_widget = _starts_as_widget_view(self._initial_args, self.settings_store)
        GLib.set_prgname(app_id)
        super().__init__(application_id=app_id, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self._window: Gtk.ApplicationWindow | None = None
        self._overlay_mode: bool = False
        self._overlay_backdrop: Gtk.Overlay | None = None
        self._overlay_card: Gtk.Overlay | None = None
        self._overlay_grip: Gtk.Image | None = None
        self._overlay_card_size: tuple[int, int] = OVERLAY_DEFAULT_SIZE
        self._overlay_anchor: tuple[str, int] | None = _extract_anchor_from_args(self._initial_args)
        self._overlay_monitor_name: str | None = _extract_monitor_from_args(self._initial_args)
        self._overlay_resizing: bool = False
        self._overlay_just_resized: bool = False
        self._overlay_resize_origin: tuple[int, int] = OVERLAY_DEFAULT_SIZE
        self._overlay_halign: str = "end"
        self._overlay_valign: str = "start"
        self._overlay_dialog_depth: int = 0
        set_language(self.settings_store.get("language", "auto"))

        self.favorites_store = FavoritesStore()
        self.history_store = HistoryStore()
        self.song_log_store = SongLogStore()
        self.last_station_store = LastStationStore()
        self.topic_queue_store = TopicQueueStore()
        self.playlists_store = AudioPlaylistStore()
        self.playlists_store.load()
        self._active_playlist_id: str | None = None
        self._active_playlist_entry_id: str | None = None
        self._last_playlist_undo_token: PlaylistUndoToken | None = None
        self.podcast_store = PodcastStore()
        self.podcast_client = PodcastClient()
        self._last_saved_pod_key: str = ""
        self._last_saved_pod_sec: float = 0.0
        self._last_saved_pod_status: str = ""
        self._podcast_results: list[PodcastShow] = []
        self._selected_podcast: PodcastShow | None = None
        self._selected_episodes: list[AudioContribution] = []
        self._loading_podcast_id: str | None = None
        self._podcast_feed_loading: bool = False
        self._podcast_feed_error: str | None = None
        self._podcast_searching: bool = False
        self._podcast_search_gen: int = 0
        self._podcast_feed_gen: int = 0
        self.schedule_store = ScheduleStore(on_saved=lambda _doc: GLib.idle_add(self._on_schedules_changed))
        self.streaming_auth_store = StreamingAuthStore()
        self.streaming_favorites_store = StreamingFavoritesStore()
        self.spotify_client = SpotifyClient(self.streaming_auth_store)
        self.apple_music_client = AppleMusicClient(self.streaming_auth_store)
        self.mpris_bridge = MprisBridge()
        self._streaming_now: dict[str, Any] | None = None
        self._mpris_poll_id: int = 0
        self._timer_sync = TimerSync(exec_path=installed_exec_path())
        self.catalog_client = RadioBrowserClient()
        self.topic_aggregator = TopicSearchAggregator()
        self._ask_runner = AskRunner()
        self._ai_helpers: list[dict[str, Any]] = []
        self._ai_helpers_loading: bool = False
        self._ask_ai_gen: int = 0
        self._ask_worker_thread: threading.Thread | None = None
        self._ask_cancelling: bool = False
        self.mpris: MprisService | None = None
        self.theme = ThemeManager(
            appearance=self.settings_store.get("appearance", "system"),
            corners_mode=self.settings_store.get("corners", "windows"),
            app_skin=self.settings_store.get("app_skin", "native"),
        )
        self.tile_fetcher = TileFetcher(on_tile_ready=self._on_tile_ready_bg)
        self.player = MpvPlayer(
            volume=int(self.settings_store.get("volume", 75)),
            on_change=self._on_playback_change_bg,
            on_eof=self._on_playback_eof_bg,
        )
        if bool(self.settings_store.get("muted", False)):
            self.player.set_muted(True)

        # Catalog & filter state
        self._all_stations: list[RadioStation] = build_seed_stations()
        self._remote_hits: list[RadioStation] = []
        self._filtered_stations: list[RadioStation] = list(self._all_stations)
        self._catalog_source = _("Built-in starter list")
        self._catalog_loading = False
        self._catalog_offline = False
        self._remote_searching = False
        self._failed_uuids: set[str] = set()

        self._active_view_id: str = self.settings_store.get("last_view", "atlas")
        valid_views = {v.id for v in VIEW_TABS} | {"topics", "library", "music"}
        if self.settings_store.get("ai_enabled") is True:
            valid_views.add("ask_ai")
        if self._active_view_id not in valid_views:
            self._active_view_id = "atlas"
        self._last_map_view_id: str = self._active_view_id if self._active_view_id not in ("topics", "ask_ai", "library", "music") else "atlas"
        self._last_2d_view_id: str = self._last_map_view_id if self._last_map_view_id != "atlas" else "world"
        self._right_panel_mode: str = "stations" if bool(self.settings_store.get("drawer_open", False)) else ""
        self._preview_station: RadioStation | None = None
        self._queue_undo_snapshot: list[AudioContribution] = []
        self._queue_undo_timer_id: int = 0
        self._small_tab: str = "favorites"  # favorites | stations | queue
        self._nav_extended: bool = True
        self._topic_search_gen: int = 0
        self._continent_filter_only: bool = True
        self._active_category: str = "all"
        self._search_query: str = ""
        self._widget_search_query: str = ""
        self._widget_remote_hits: list[RadioStation] = []
        self._widget_remote_searching: bool = False
        self._widget_remote_search_gen: int = 0
        self._sort_by: str = "popular"
        self._hd_only: bool = False
        self._exact_geo_only: bool = False
        self._selected_cluster: StationCluster | None = None
        self._settings_open: bool = False   # any side page (settings or schedule) is open
        self._page: str = "explore"          # explore | settings | schedule
        self._widget_view: bool = bool(self._start_widget)
        self._small_view: bool = False
        self._return_to_widget_after_overlay: bool = False
        self._small_show_stations: bool = (
            not self.favorites_store.items and not bool(self.settings_store.get("favorites_open", True))
        )
        self._last_removed_fav: tuple[int, RadioStation] | None = None
        self._search_timer_id: int = 0
        self._vol_save_timer_id: int = 0
        self._toast_timer_id: int = 0
        self._sleep_timer_id: int = 0
        self._streaming_stop_id: int = 0
        self._streaming_stop_end_epoch: int = 0
        self._sleep_remaining: int = 0
        self._sleep_pre_fade_vol: int | None = None
        self._scan_timer_id: int = 0
        self._scan_remaining: int = 0
        self._window_visible: bool = False
        self._window_ever_shown: bool = False
        self._deferred_loads: bool = False   # catalog + AI helpers wait for the first show (scheduled cold start)
        # Scheduled starts
        self._sched_cold: bool = False        # this process was started by --run-scheduled
        self._sched_watch: dict[str, Any] | None = None   # {"id", "station", "attempts", "retry_id"}
        self._sched_autostop: bool = False    # the sleep timer is a schedule's "stop after"
        self._sched_tick_id: int = 0
        self._sched_exact_id: int = 0
        self._sched_monitor: Gio.FileMonitor | None = None
        self._sched_undo = None
        self._timer_sync_id: int = 0
        self._timer_sync_busy: bool = False
        self._timer_sync_again: bool = False
        self._timer_retry_id: int = 0
        self._timer_failed: bool = False
        self._sched_quit_id: int = 0         # delayed quit of a hidden schedule-only process
        self._last_schedule_sig: tuple = ()
        self._last_snapshot: PlaybackSnapshot = self.player.snapshot()
        self._starttime = pidfile.process_starttime(os.getpid())

        # Widgets assigned in do_activate
        self._main_stack: Gtk.Stack | None = None
        self._center_overlay: Gtk.Overlay | None = None
        self._center_stack: Gtk.Stack | None = None
        self._map_stack: Gtk.Stack | None = None
        self._tabs_scroll: Gtk.ScrolledWindow | None = None
        self._cat_scroll: Gtk.ScrolledWindow | None = None
        self._topic_view: TopicSearchView | None = None
        self._ask_ai_view: AskAiView | None = None
        self._globe: EarthGlobeWidget | None = None
        self._osm_map: OsmMapWidget | None = None
        self._favorites_panel: FavoritesPanel | None = None
        self._station_drawer: StationDrawer | None = None
        self._up_next_panel: UpNextPanel | None = None
        self._right_stack: Gtk.Stack | None = None
        self._explore_header: Gtk.Box | None = None
        self._nav_rail: Gtk.Box | None = None
        self._nav_buttons: dict[str, tuple[Gtk.Button, str, str]] = {}
        self._mode_buttons: dict[str, Gtk.Button] = {}
        self._mode_bar: Gtk.Box | None = None
        self._surp_btn: Gtk.Button | None = None
        self._brand_lbl: Gtk.Label | None = None
        self._list_station_drawer: StationDrawer | None = None
        self._region_btn: Gtk.MenuButton | None = None
        self._region_menu_buttons: dict[str, Gtk.Button] = {}
        self._map_opts_btn: Gtk.MenuButton | None = None
        self._preview_card: Gtk.Box | None = None
        self._preview_name_lbl: Gtk.Label | None = None
        self._preview_meta_lbl: Gtk.Label | None = None
        self._preview_fav_btn: Gtk.Button | None = None
        self._preview_menu_wrap: Gtk.Box | None = None
        self._preview_menu_btn: Gtk.MenuButton | None = None
        self._queue_undo_bar: Gtk.Box | None = None
        self._queue_undo_lbl: Gtk.Label | None = None
        self._small_header: Gtk.Box | None = None
        self._small_tab_buttons: dict[str, Gtk.Button] = {}
        self._now_bar: NowPlayingBar | None = None
        self._settings_page: SettingsPage | None = None
        self._schedule_page: SchedulePage | None = None
        self._streaming_view: StreamingView | None = None
        self._clock_wrap: Gtk.Overlay | None = None
        self._clock_btn: Gtk.Button | None = None
        self._clock_badge: Gtk.Label | None = None
        self._map_toggle_btn: Gtk.Button | None = None
        self._small_view_btn: Gtk.Button | None = None
        self._widget_view_btn: Gtk.Button | None = None
        self._body_row: Gtk.Box | None = None
        self._widget_view_ctrl: WidgetPlayerView | None = None
        self._hud_hide_map_btn: Gtk.Button | None = None
        self._search_entry: Gtk.SearchEntry | None = None
        self._tab_buttons: dict[str, Gtk.Button] = {}
        self._cat_buttons: dict[str, Gtk.Button] = {}
        self._skin_buttons: dict[str, Gtk.Button] = {}
        self._skin_menu_buttons: dict[str, Gtk.Button] = {}
        self._map_overlay: Gtk.Overlay | None = None
        self._skin_bar: Gtk.Box | None = None
        self._skin_menu_btn: Gtk.MenuButton | None = None
        self._hud_right: Gtk.Box | None = None
        self._hud_count_lbl: Gtk.Label | None = None
        self._offline_btn: Gtk.Button | None = None
        self._scope_btn: Gtk.Button | None = None
        self._borders_btn: Gtk.Button | None = None
        self._rotate_btn: Gtk.Button | None = None
        self._day_night_btn: Gtk.Button | None = None
        self._zoom_lbl: Gtk.Label | None = None
        self._toast_lbl: Gtk.Label | None = None
        self._attr_lbl: Gtk.Label | None = None
        self._fav_toggle_btn: Gtk.Button | None = None
        self._drawer_toggle_btn: Gtk.Button | None = None
        self._shortcuts_btn: Gtk.MenuButton | None = None
        self._shortcuts_lbl: Gtk.Label | None = None
        self._gear_btn: Gtk.Button | None = None

        # Resizable columns: [favorites | map | station list]
        self._cols_outer: Gtk.Paned | None = None
        self._cols_inner: Gtk.Paned | None = None
        self._left_w: int = int(self.settings_store.get("left_width", 0) or 0)
        self._right_w: int = int(self.settings_store.get("right_width", 0) or 0)
        self._cols_applying: bool = False
        self._cols_ready: bool = False
        self._cols_pointer_down: bool = False
        self._cols_apply_id: int = 0
        self._width_watcher: WidthWatcher | None = None
        self._cols_save_id: int = 0

    # --- Skin resolution ---

    def _current_skin(self) -> MapSkin:
        pref = self.settings_store.get("skin", "auto")
        return skin_from_id(None if pref == "auto" else pref, prefer_dark=self.theme.is_dark)

    # --- GTK Application lifecycle ---

    def do_activate(self) -> None:
        if self._window is not None:
            self._show_window()
            return

        # Harden GTK primary selection paste
        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            try:
                gtk_settings.set_property("gtk-enable-primary-paste", False)
            except Exception:
                pass

        self.hold()
        pidfile.write()
        self.theme.apply(force=True)
        self.theme.add_listener(self._on_theme_changed)

        self._build_window()
        self._install_signals()
        self.mpris = MprisService(
            on_play=lambda: GLib.idle_add(self._mpris_play),
            on_pause=lambda: GLib.idle_add(self.player.pause),
            on_play_pause=lambda: GLib.idle_add(self._toggle_play_pause),
            on_stop=lambda: GLib.idle_add(self._stop_playback),
            on_next=lambda: GLib.idle_add(self._step_station, 1),
            on_previous=lambda: GLib.idle_add(self._step_station, -1),
            on_volume=lambda v: GLib.idle_add(self._on_volume_changed, v),
            on_raise=lambda: GLib.idle_add(self._show_window),
            on_quit=lambda: GLib.idle_add(self._quit_completely),
            on_seek=lambda s: GLib.idle_add(self._seek_to, s),
            on_seek_relative=lambda d: GLib.idle_add(self._seek_relative, d),
        )
        self._publish_status()

        # Restore last station (paused/ready to resume, not auto-playing)
        last = self.last_station_store.load()
        if last is not None:
            self._last_snapshot = PlaybackSnapshot(
                status="stopped",
                station=last,
                volume=int(self.settings_store.get("volume", 75)),
                muted=bool(self.settings_store.get("muted", False)),
            )
            self._now_bar.update(self._last_snapshot, is_favorite=self.favorites_store.is_favorite(last.uuid))
            self._sync_ai_context()

        # Scheduled starts: in-process check every 15 s and on file change, timer units in step
        self._start_schedule_watch()

        # Apply initial CLI args (e.g., --toggle-play or --page settings)
        self._sched_cold = "--run-scheduled" in self._initial_args
        silent_action = self._handle_args(self._initial_args, from_startup=True)
        if not silent_action:
            self._show_window()

        # Load cached/live catalog in background (a scheduled cold start waits for the first show)
        if self._sched_cold and not self._window_ever_shown:
            self._deferred_loads = True
        else:
            self._load_catalog_async(force_refresh=False)
            self._refresh_ai_helpers_async()

        # Periodic theme reload (5s)
        GLib.timeout_add_seconds(5, self._on_theme_poll)

    def _install_signals(self) -> None:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self._on_sigusr1)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_sigterm)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_sigterm)

    def _on_sigusr1(self) -> bool:
        words = pidfile.take_request()
        if words:
            if "--toggle" in words:
                if self._window_visible:
                    self._hide_window()
                    return True
                rest = [w for w in words if w != "--toggle"]
                if rest:
                    self._handle_args(rest, from_startup=False)
                else:
                    self._show_window()
                return True
            self._handle_args(words, from_startup=False)
        else:
            if self._window_visible:
                self._hide_window()
            else:
                self._show_window()
        return True

    def _on_sigterm(self) -> bool:
        self._quit_completely()
        return False

    def _handle_args(self, args: list[str], *, from_startup: bool) -> bool:
        """Process request args. Returns True if action should stay silent (don't show window)."""
        if "--quit" in args:
            GLib.idle_add(self._quit_completely)
            return True
        if "--run-scheduled" in args:
            # from the schedule's systemd user service: never raise or show the window
            self._run_scheduled(cold=from_startup)
            return True
        if "--resume" in args and self._last_snapshot.station is not None:
            self._play_station(self._last_snapshot.station)
        if from_startup:
            GLib.idle_add(lambda: (self._consume_relaunch_state(), False)[1])
        if "--toggle-play" in args:
            self._toggle_play_pause()
            return from_startup
        if "--stop" in args:
            self._stop_playback()
            return from_startup
        anchor = _extract_anchor_from_args(args)
        if anchor is not None:
            self._overlay_anchor = anchor
        mon_name = _extract_monitor_from_args(args)
        if mon_name is not None:
            self._overlay_monitor_name = mon_name
        if (anchor is not None or mon_name is not None) and self._overlay_mode:
            self._apply_overlay_monitor()
            self._position_overlay_card()
        if "--view" in args:
            idx = args.index("--view")
            if idx + 1 < len(args):
                mode = args[idx + 1].strip().lower()
                self._apply_view_mode(mode)
        if "--widget" in args:
            self._apply_view_mode("widget")
        if "--full" in args:
            self._apply_view_mode("full")
        if "--page" in args:
            idx = args.index("--page")
            if idx + 1 < len(args) and args[idx + 1] == "settings":
                self._show_window()
                self._set_settings_open(True)
                return False
            if idx + 1 < len(args) and args[idx + 1] == "schedule":
                self._show_window()
                self._set_schedule_open(True)
                return False
        if "--tab" in args:
            idx = args.index("--tab")
            if idx + 1 < len(args):
                self._show_window()
                self._select_view(args[idx + 1])
                return False
        if not from_startup:
            self._show_window()
        return False

    def _build_window(self) -> None:
        win = Gtk.ApplicationWindow(application=self)
        win.set_title("Audio Atlas")
        win.set_decorated(False)
        win.add_css_class("erm-window")
        self._overlay_mode = bool(self._app_id == WIDGET_APP_ID and _layer_shell_available())
        if self._overlay_mode and Gtk4LayerShell is not None:
            win.add_css_class("erm-overlay-window")
            Gtk4LayerShell.init_for_window(win)
            Gtk4LayerShell.set_namespace(win, OVERLAY_NAMESPACE)
            Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
            Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.ON_DEMAND)
            for edge in (
                Gtk4LayerShell.Edge.TOP,
                Gtk4LayerShell.Edge.BOTTOM,
                Gtk4LayerShell.Edge.LEFT,
                Gtk4LayerShell.Edge.RIGHT,
            ):
                Gtk4LayerShell.set_anchor(win, edge, True)
            Gtk4LayerShell.set_exclusive_zone(win, 0)
            self._window = win
            self._apply_overlay_monitor()
            ws = self.settings_store.get("widget_size", list(OVERLAY_DEFAULT_SIZE))
            w = int(ws[0]) if isinstance(ws, list) and len(ws) == 2 else OVERLAY_DEFAULT_SIZE[0]
            h = int(ws[1]) if isinstance(ws, list) and len(ws) == 2 else OVERLAY_DEFAULT_SIZE[1]
            min_w, min_h = (320, 360) if self._small_view else (300, 110)
            self._overlay_card_size = (max(min_w, w), max(min_h, h))
        elif self._widget_view:
            w, h = self.settings_store.get("widget_size", [380, 520])
            win.set_default_size(max(300, int(w)), max(110, int(h)))
            win.set_size_request(300, 110)
        elif self._small_view:
            w, h = self.settings_store.get("widget_size", [380, 520])
            win.set_default_size(max(320, int(w)), max(360, int(h)))
            win.set_size_request(320, 360)
        else:
            w, h = self.settings_store.get("window_size", [1260, 780])
            win.set_default_size(int(w), int(h))
            win.set_size_request(640, 460)
        win.connect("notify::default-height", lambda *_a: self._on_window_height_changed())
        win.connect("close-request", self._on_close_request)
        self._window = win

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Compact Mini-player header (visible only in Small view)
        small_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        small_hdr.add_css_class("erm-topbar")
        small_hdr.set_visible(False)
        for sid, slbl in (("favorites", _("Favorites")), ("stations", _("Stations")), ("queue", _("Up Next"))):
            sb = Gtk.Button(label=slbl)
            sb.add_css_class("erm-mode-btn")
            sb.set_focus_on_click(False)
            sb.connect("clicked", lambda _b, k=sid: self._set_small_tab(k))
            self._small_tab_buttons[sid] = sb
            small_hdr.append(sb)
        small_spacer = Gtk.Box()
        small_spacer.set_hexpand(True)
        small_hdr.append(small_spacer)

        expand_btn = Gtk.Button(label=f"⤢ {_('Full view')}")
        expand_btn.add_css_class("erm-btn")
        expand_btn.set_focus_on_click(False)
        expand_btn.set_tooltip_text(_("Expand to full view"))
        expand_btn.connect("clicked", lambda _b: self._toggle_small_view())
        small_hdr.append(expand_btn)

        s_gear = Gtk.Button(label="\U000F0493")
        s_gear.add_css_class("erm-icon-btn")
        s_gear.set_focus_on_click(False)
        s_gear.set_tooltip_text(_("Settings"))
        s_gear.connect("clicked", lambda _b: self._set_settings_open(True))
        small_hdr.append(s_gear)
        self._small_header = small_hdr
        root.append(small_hdr)

        # Main horizontal body: [Nav Rail | Workspace Area]
        body_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        body_row.set_vexpand(True)
        body_row.set_hexpand(True)

        # Left Navigation Rail
        nav_rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        nav_rail.add_css_class("erm-nav-rail")
        nav_rail.set_size_request(164, -1)
        self._nav_rail = nav_rail

        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        brand.set_margin_top(2)
        brand.set_margin_bottom(6)
        brand.set_margin_start(6)
        brand.set_margin_end(6)
        logo = Gtk.Label(label="󰖟")
        logo.add_css_class("erm-title")
        brand.append(logo)
        title_lbl = Gtk.Label(label="Audio Atlas")
        title_lbl.add_css_class("erm-title")
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        brand.append(title_lbl)
        self._brand_lbl = title_lbl
        nav_rail.append(brand)

        def make_nav(nav_id: str, icon_txt: str, label_txt: str, cb) -> Gtk.Button:
            b = Gtk.Button(label=f"{icon_txt}  {label_txt}")
            b.add_css_class("erm-nav-btn")
            b.set_halign(Gtk.Align.FILL)
            b.set_focus_on_click(False)
            b.set_tooltip_text(label_txt)
            child = b.get_child()
            if isinstance(child, Gtk.Label):
                child.set_xalign(0.0)
                child.set_ellipsize(Pango.EllipsizeMode.END)
            b.connect("clicked", lambda _b: cb())
            self._nav_buttons[nav_id] = (b, icon_txt, label_txt)
            return b

        nav_rail.append(make_nav("explore", "🌐", _("Explore"), self._open_explore))
        nav_rail.append(make_nav("library", "★", _("Library"), lambda: self._select_view("library")))
        nav_rail.append(make_nav("topics", "🎙", _("Topics"), lambda: self._select_view("topics")))
        nav_rail.append(make_nav("music", "🎵", _("Music"), lambda: self._select_view("music")))

        # Scheduled starts button with live badge
        clock_wrap = Gtk.Overlay()
        clock_btn = make_nav(
            "schedule",
            "\U000F0150",
            _("Schedule"),
            lambda: self._set_schedule_open(self._page != "schedule"),
        )
        clock_wrap.set_child(clock_btn)
        badge = Gtk.Label(label="")
        badge.add_css_class("erm-count-badge")
        badge.set_halign(Gtk.Align.END)
        badge.set_valign(Gtk.Align.START)
        badge.set_can_target(False)
        badge.set_visible(False)
        clock_wrap.add_overlay(badge)
        self._clock_wrap = clock_wrap
        self._clock_btn = clock_btn
        self._clock_badge = badge
        nav_rail.append(clock_wrap)

        nav_spacer = Gtk.Box()
        nav_spacer.set_vexpand(True)
        nav_rail.append(nav_spacer)
        nav_rail.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        ask_ai_btn = make_nav("ask_ai", "✨", _("Ask AI"), lambda: self._select_view("ask_ai"))
        ask_ai_btn.set_visible(self._ai_enabled_effective())
        self._tab_buttons["ask_ai"] = ask_ai_btn
        nav_rail.append(ask_ai_btn)

        widget_btn = make_nav("widget", "◱", _("Widget player"), self._toggle_widget_view)
        widget_btn.set_tooltip_text(_("Widget player"))
        self._widget_view_btn = widget_btn
        nav_rail.append(widget_btn)
        self._small_view_btn = None

        shortcuts_lbl = Gtk.Label(label=f"?  {_('Shortcuts')}")
        shortcuts_lbl.set_xalign(0.0)
        shortcuts_lbl.set_hexpand(True)
        shortcuts_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        shortcuts_btn = Gtk.MenuButton()
        shortcuts_btn.set_child(shortcuts_lbl)
        shortcuts_btn.add_css_class("erm-nav-btn")
        shortcuts_btn.set_halign(Gtk.Align.FILL)
        shortcuts_btn.set_focus_on_click(False)
        shortcuts_btn.set_tooltip_text(_("Keyboard shortcuts (?)"))
        shortcuts_btn.set_popover(self._build_shortcuts_popover())
        self._shortcuts_btn = shortcuts_btn
        self._shortcuts_lbl = shortcuts_lbl
        nav_rail.append(shortcuts_btn)

        gear_btn = make_nav(
            "settings",
            "\U000F0493",
            _("Settings"),
            lambda: self._set_settings_open(self._page != "settings"),
        )
        self._gear_btn = gear_btn
        nav_rail.append(gear_btn)

        hide_btn = make_nav("hide", "✕", _("Hide window"), self._hide_window)
        hide_btn.set_tooltip_text(_("Hide window (radio keeps playing)"))
        nav_rail.append(hide_btn)

        body_row.append(nav_rail)

        # Compatibility stubs
        self._tabs_scroll = Gtk.ScrolledWindow()
        self._tabs_scroll.set_visible(False)
        self._fav_toggle_btn = None
        self._map_toggle_btn = None

        # Right workspace column: [Explore Header (contextual) | Paned(Main Stack | Right Panel)]
        workspace_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        workspace_col.set_hexpand(True)
        workspace_col.set_vexpand(True)

        # Explore contextual header (shown ONLY in Explore Radio)
        explore_hdr = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._explore_header = explore_hdr

        topbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        topbar.add_css_class("erm-explore-bar")

        # 3D Globe | 2D Map | List mode switcher
        mode_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        mode_bar.add_css_class("erm-mode-bar")
        for mid, mlbl in (("atlas", _("3D Globe")), ("world", _("2D Map")), ("list", _("List"))):
            mb = Gtk.Button(label=mlbl)
            mb.add_css_class("erm-mode-btn")
            mb.set_focus_on_click(False)
            mb.connect("clicked", lambda _b, m=mid: self._set_explore_mode(m))
            self._mode_buttons[mid] = mb
            mode_bar.append(mb)
        self._mode_bar = mode_bar
        topbar.append(mode_bar)

        # Region selector dropdown (World + 6 continents)
        region_btn = Gtk.MenuButton(label=_("World"))
        region_btn.add_css_class("erm-btn")
        region_btn.set_focus_on_click(False)
        region_btn.set_tooltip_text(_("Region"))
        region_pop = Gtk.Popover()
        r_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        for rid in ("world", *CONTINENT_IDS):
            rv = view_from_id(rid)
            rb = Gtk.Button(label=_(rv.label_key))
            rb.add_css_class("erm-btn")
            rb.set_focus_on_click(False)
            rb.connect(
                "clicked",
                lambda _b, r=rid, pop=region_pop: (pop.popdown(), self._select_region(r)),
            )
            self._region_menu_buttons[rid] = rb
            r_box.append(rb)
        region_pop.set_child(r_box)
        region_btn.set_popover(region_pop)
        self._region_btn = region_btn
        topbar.append(region_btn)

        # Search field (shown in Explore & Mini-player Stations)
        search = Gtk.SearchEntry()
        search.add_css_class("erm-search")
        search.set_placeholder_text(_("Search stations, cities, countries, genres… (/)"))
        search.set_hexpand(True)
        search.connect("search-changed", self._on_search_changed)
        search.connect("activate", self._on_search_submit)
        guard_text_field(search, max_length=160)
        self._search_entry = search
        topbar.append(search)

        surp_btn = Gtk.Button(label="🎲")
        surp_btn.add_css_class("erm-icon-btn")
        surp_btn.set_focus_on_click(False)
        surp_btn.set_tooltip_text(_("Tune to a random station (R)"))
        surp_btn.connect("clicked", lambda _b: self._surprise_me())
        self._surp_btn = surp_btn
        topbar.append(surp_btn)

        drawer_btn = Gtk.Button(label="☰")
        drawer_btn.add_css_class("erm-icon-btn")
        drawer_btn.set_focus_on_click(False)
        drawer_btn.set_tooltip_text(_("Toggle station drawer"))
        drawer_btn.connect("clicked", lambda _b: self._toggle_station_drawer())
        self._drawer_toggle_btn = drawer_btn
        topbar.append(drawer_btn)

        # Map options popover (skins, borders, auto-rotate, day/night)
        map_opts_btn = Gtk.MenuButton(label=f"🗺 {_('Map options')}")
        map_opts_btn.add_css_class("erm-btn")
        map_opts_btn.set_focus_on_click(False)
        map_opts_btn.set_tooltip_text(_("Map options"))
        opts_pop = Gtk.Popover()
        o_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        o_hdr = Gtk.Label(label=_("MAP SKIN"))
        o_hdr.add_css_class("erm-section-title")
        o_hdr.set_xalign(0.0)
        o_box.append(o_hdr)
        for sk in MAP_SKINS:
            mbtn = Gtk.Button(label=_(sk.label_key))
            mbtn.add_css_class("erm-btn")
            mbtn.set_focus_on_click(False)
            mbtn.set_tooltip_text(sk.attribution)
            mbtn.connect(
                "clicked",
                lambda _b, sid=sk.id, pop=opts_pop: (pop.popdown(), self._select_skin(sid)),
            )
            self._skin_menu_buttons[sk.id] = mbtn
            o_box.append(mbtn)
        o_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        borders_btn = Gtk.Button(label=_("Borders"))
        borders_btn.add_css_class("erm-btn")
        borders_btn.set_focus_on_click(False)
        borders_btn.set_tooltip_text(_("Show or hide country border lines (B)"))
        borders_btn.connect("clicked", lambda _b: self._toggle_borders())
        self._borders_btn = borders_btn
        o_box.append(borders_btn)

        rot_btn = Gtk.Button(label=_("Auto-rotate"))
        rot_btn.add_css_class("erm-btn")
        rot_btn.set_focus_on_click(False)
        rot_btn.set_tooltip_text(_("Toggle Atlas idle rotation"))
        rot_btn.connect("clicked", lambda _b: self._toggle_auto_rotate())
        self._rotate_btn = rot_btn
        o_box.append(rot_btn)

        dn_btn = Gtk.Button(label=_("Live Day/Night terminator"))
        dn_btn.add_css_class("erm-btn")
        dn_btn.set_focus_on_click(False)
        dn_btn.set_tooltip_text(_("Toggle live Day/Night solar terminator"))
        dn_btn.connect("clicked", lambda _b: self._toggle_day_night())
        self._day_night_btn = dn_btn
        o_box.append(dn_btn)

        opts_pop.set_child(o_box)
        map_opts_btn.set_popover(opts_pop)
        self._map_opts_btn = map_opts_btn
        self._skin_menu_btn = map_opts_btn
        topbar.append(map_opts_btn)
        explore_hdr.append(topbar)

        # Genre filter strip (inside Explore header)
        cat_scroll = make_scroll_strip(Gtk.ScrolledWindow())
        cat_scroll.add_css_class("erm-strip-cats")
        cat_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        cat_bar.add_css_class("erm-cat-bar")
        for cat in CATEGORIES:
            cbtn = Gtk.Button(label=_(cat.label_key))
            cbtn.add_css_class("erm-chip")
            cbtn.set_focus_on_click(False)
            cbtn.connect("clicked", lambda _b, cid=cat.id: self._select_category(cid))
            self._cat_buttons[cat.id] = cbtn
            cat_bar.append(cbtn)
        cat_scroll.set_child(cat_bar)
        self._cat_scroll = cat_scroll
        explore_hdr.append(cat_scroll)
        workspace_col.append(explore_hdr)

        # Main 2-column paned area: [Center Stack | Optional Right Panel (Stations / Up Next)]
        explore_box = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        explore_box.add_css_class("erm-columns")
        explore_box.set_vexpand(True)
        explore_box.set_hexpand(True)
        explore_box.set_resize_start_child(True)
        explore_box.set_shrink_start_child(False)
        explore_box.set_resize_end_child(False)
        explore_box.set_shrink_end_child(False)
        self._cols_outer = explore_box
        self._cols_inner = None

        menu_actions = self._station_menu_actions()
        self._favorites_panel = FavoritesPanel(
            on_play=self._play_and_focus_station,
            menu_actions=menu_actions,
            on_move=self._move_favorite,
            on_undo=self._undo_remove_favorite,
            on_toggle_favorite=self._toggle_favorite,
            on_clear_history=self._clear_history,
            on_clear_songs=self._clear_songs,
            on_export_songs=self._export_songs_csv,
            on_copy_song=self._copy_song_title,
            on_lookup_song=self._lookup_song,
            on_add_custom=self._open_custom_station_dialog,
            on_import_playlist=self._import_playlist_dialog,
            on_export_m3u=self._export_favorites_m3u,
            on_export_json=self._export_favorites_json,
            on_sync_maprisma=self._sync_from_maprisma,
            on_play_contribution=self._play_contribution,
            on_remove_queue=self._remove_from_queue,
            on_clear_queue=self._clear_queue,
            on_open_contribution_website=self._open_safe_https_url,
            show_queue_tab=False,
            playlists_store=self.playlists_store,
            on_play_playlist=self._play_playlist,
            on_play_playlist_entry=self._play_playlist_entry,
            on_play_playlist_prev=self._play_prev_in_playlist,
            on_play_playlist_next=self._play_next_in_playlist,
            on_send_spotify_queue=self._confirm_send_playlist_to_spotify_queue,
            is_spotify_connected=self.spotify_client.is_connected,
            on_playlists_changed=self._refresh_playlists_ui,
            on_toast=lambda m: self._show_toast(m, 2500),
            on_ask_ai_playlists=self._open_ask_ai_playlists,
            on_open_playlist_builder=lambda pid: self._open_playlist_builder(target_playlist_id=pid),
            on_undo_playlist=self._handle_undo_playlist_click,
            has_playlist_undo=lambda: self._last_playlist_undo_token is not None,
            on_record_playlist_undo=lambda tok: setattr(self, "_last_playlist_undo_token", tok),
        )

        # Center overlay + stack (every top-level workspace lives here so NowPlayingBar stays docked!)
        center_overlay = Gtk.Overlay()
        center_overlay.set_hexpand(True)
        center_overlay.set_vexpand(True)
        self._center_overlay = center_overlay

        main_stack = Gtk.Stack()
        main_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        main_stack.set_transition_duration(140)
        main_stack.set_vexpand(True)
        main_stack.set_hexpand(True)
        main_stack.set_hhomogeneous(False)
        self._main_stack = main_stack
        self._center_stack = main_stack

        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)
        self._map_overlay = overlay

        map_stack = Gtk.Stack()
        map_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        map_stack.set_transition_duration(180)
        map_stack.set_hexpand(True)
        map_stack.set_vexpand(True)
        self._map_stack = map_stack

        self._globe = EarthGlobeWidget(
            on_play_station=self._on_map_station_clicked,
            on_select_cluster=self._on_cluster_selected,
            on_clear_selection=self._clear_cluster_selection,
            on_zoom_changed=self._on_zoom_changed,
        )
        self._globe.set_auto_rotate(bool(self.settings_store.get("auto_rotate", True)))
        self._globe.set_day_night(bool(self.settings_store.get("day_night", True)))

        self._osm_map = OsmMapWidget(
            tile_fetcher=self.tile_fetcher,
            on_play_station=self._on_map_station_clicked,
            on_select_cluster=self._on_cluster_selected,
            on_clear_selection=self._clear_cluster_selection,
            on_zoom_changed=self._on_zoom_changed,
        )
        self._osm_map.set_show_borders(bool(self.settings_store.get("show_borders", True)))

        map_stack.add_named(self._globe, "atlas")
        map_stack.add_named(self._osm_map, "map")
        overlay.set_child(map_stack)

        self._attach_map_hud(overlay)
        self._attach_preview_card(overlay)
        main_stack.add_named(overlay, "geo")

        # Full-width Library page (Favorites | Recent | Songs)
        main_stack.add_named(self._favorites_panel, "library")

        self._topic_view = TopicSearchView(
            on_search=self._on_topic_search,
            on_play=self._play_contribution,
            on_toggle_queue=self._toggle_queue_item,
            on_open_website=self._open_safe_https_url,
            on_cancel=self._cancel_topic_search,
            on_ask_ai=self._open_ask_ai_from_topics,
            on_planned_search=self._on_planned_topic_search,
            on_schedule_hit=self._schedule_planned_radio_hit,
            on_subscribe_podcast=self._subscribe_planned_podcast,
            on_add_to_playlist=lambda c: self._yield_overlay_for_dialog(
                show_add_to_playlist_dialog(
                    None if self._overlay_mode else self._window,
                    self.playlists_store,
                    contribution=c,
                    on_changed=self._refresh_playlists_ui,
                    on_toast=lambda m: self._show_toast(m, 2500),
                )
            ),
        )
        main_stack.add_named(self._topic_view, "topics")

        self._ask_ai_view = AskAiView(
            on_ask=self._on_ask_ai_submit,
            on_cancel=self._on_ask_ai_cancel,
            on_open_settings=lambda: (
                self._set_settings_open(True),
                self._settings_page.select_category("ai") if self._settings_page else None,
            ),
            on_select_helper=lambda hid: self._on_setting_changed("ai_helper", hid),
            on_refresh_helpers=self._refresh_ai_helpers_async,
            on_dismiss_token_hint=self._on_ask_ai_dismiss_token_hint,
            on_copy_answer=lambda text: self._copy_to_clipboard(text, _("Answer copied")),
            on_run_topic_search=self._run_ai_topic_search,
            on_apply_station_filter=self._apply_ai_station_filter,
            on_set_typed_only=lambda val: self._on_setting_changed("ai_typed_only", bool(val)),
            on_set_share_favorites=lambda val: self._on_setting_changed("ai_share_favorites", bool(val)),
            on_play_streaming=self._play_streaming_item,
            on_toggle_favorite_streaming=self._toggle_streaming_favorite,
            on_schedule_streaming=self._schedule_streaming_item,
            is_streaming_favorite=lambda it: self.streaming_favorites_store.is_favorite(it.provider, it.id),
            on_apply_playlist_action=self._apply_ai_playlist_action_ui,
            on_add_streaming_to_playlist=lambda it: show_add_to_playlist_dialog(
                self._window,
                self.playlists_store,
                streaming_item=it,
                on_changed=self._refresh_playlists_ui,
                on_toast=lambda m: self._show_toast(m, 2500),
            ),
        )
        main_stack.add_named(self._ask_ai_view, "ask_ai")

        # Music streaming view
        self._streaming_view = StreamingView(
            favorites_store=self.streaming_favorites_store,
            spotify_client=self.spotify_client,
            apple_client=self.apple_music_client,
            on_play_item=self._play_streaming_item,
            on_schedule_item=self._schedule_streaming_item,
            on_favorites_changed=self._on_streaming_favorites_changed,
            on_mpris_prev=self._mpris_prev,
            on_mpris_play_pause=self._mpris_play_pause,
            on_mpris_next=self._mpris_next,
            on_mpris_refresh=self._poll_mpris_async,
            on_open_settings=self._open_music_settings,
            on_add_to_playlist=lambda it: show_add_to_playlist_dialog(
                self._window,
                self.playlists_store,
                streaming_item=it,
                on_changed=self._refresh_playlists_ui,
                on_toast=lambda m: self._show_toast(m, 2500),
            ),
            on_add_spotify_queue=self._add_spotify_item_to_queue,
            on_open_apple_podcast_url=self._resolve_and_open_apple_podcast_url,
        )
        main_stack.add_named(self._streaming_view, "music")

        # Settings page
        self._settings_page = SettingsPage(
            settings=self.settings_store.load(),
            on_back=lambda: self._set_settings_open(False),
            on_change=self._on_setting_changed,
            on_refresh_catalog=lambda: self._load_catalog_async(force_refresh=True),
            on_sync_maprisma=self._sync_from_maprisma,
            on_refresh_ai_helpers=self._refresh_ai_helpers_async,
            guides_section=self._build_guides_section(),
            streaming_auth=self.streaming_auth_store,
            on_spotify_connect=self._on_spotify_connect,
            on_spotify_disconnect=self._on_spotify_disconnect,
            on_apple_tokens_saved=self._on_apple_tokens_saved,
        )
        main_stack.add_named(self._settings_page, "settings")

        # Schedule page
        self._schedule_page = SchedulePage(
            on_back=lambda: self._set_schedule_open(False),
            on_add=lambda: self._open_schedule_editor(None),
            on_edit=lambda e: self._open_schedule_editor(None, entry=e),
            on_delete=self._delete_schedule_entry,
            on_toggle=self._toggle_schedule_entry,
            on_pause=self._set_schedules_paused,
            on_undo=self._undo_delete_schedule_entry,
        )
        self._schedule_page.set_timer_available(self._timer_sync.enabled)
        self._schedule_page.set_timer_failed(self._timer_failed)
        main_stack.add_named(self._schedule_page, "schedule")

        # Dedicated List mode view inside Explore when hide_map is active
        self._list_station_drawer = StationDrawer(
            on_play=self._play_and_focus_station,
            menu_actions=menu_actions,
            on_toggle_favorite=self._toggle_favorite,
            on_clear_cluster=self._clear_cluster_selection,
            on_reset_filters=self._reset_filters,
            on_sort_changed=self._on_sort_changed,
            on_hd_toggled=self._on_hd_toggled,
            on_exact_geo_toggled=self._on_exact_geo_toggled,
        )
        main_stack.add_named(self._list_station_drawer, "list")

        center_overlay.set_child(main_stack)

        # Shared bottom-center toast notification
        toast = Gtk.Label(label="")
        toast.add_css_class("erm-toast")
        toast.set_halign(Gtk.Align.CENTER)
        toast.set_valign(Gtk.Align.END)
        toast.set_margin_bottom(14)
        toast.set_can_target(False)
        toast.set_visible(False)
        self._toast_lbl = toast
        center_overlay.add_overlay(toast)

        explore_box.set_start_child(center_overlay)

        # Right contextual panel stack: [Stations | Up Next]
        right_stack = Gtk.Stack()
        right_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        right_stack.set_transition_duration(140)
        right_stack.set_hhomogeneous(False)
        right_stack.set_visible(bool(self._right_panel_mode))
        self._right_stack = right_stack

        self._station_drawer = StationDrawer(
            on_play=self._play_and_focus_station,
            menu_actions=menu_actions,
            on_toggle_favorite=self._toggle_favorite,
            on_clear_cluster=self._clear_cluster_selection,
            on_reset_filters=self._reset_filters,
            on_sort_changed=self._on_sort_changed,
            on_hd_toggled=self._on_hd_toggled,
            on_exact_geo_toggled=self._on_exact_geo_toggled,
            on_hide=lambda: self._set_right_panel(""),
        )
        right_stack.add_named(self._station_drawer, "stations")

        self._up_next_panel = UpNextPanel(
            on_play=self._play_contribution,
            on_move=self._move_queue_item,
            on_remove=self._remove_from_queue,
            on_clear=self._clear_queue,
            on_hide=self._close_queue_panel,
        )
        right_stack.add_named(self._up_next_panel, "queue")
        explore_box.set_end_child(right_stack)

        explore_box.connect("notify::position", self._on_column_position, "right")
        explore_box.connect("notify::max-position", lambda *_a: self._schedule_column_apply())

        workspace_col.append(explore_box)
        body_row.append(workspace_col)
        self._body_row = body_row
        root.append(body_row)

        self._widget_view_ctrl = WidgetPlayerView(
            on_open_full_app=lambda: self._apply_view_mode("full"),
            on_open_settings=lambda: self._set_settings_open(True),
            on_open_schedule=lambda: self._set_schedule_open(True),
            on_add_schedule=lambda: self._open_schedule_editor(None),
            on_toggle_play=self._widget_toggle_play_pause,
            on_stop=self._stop_playback,
            on_prev=lambda: self._step_station(-1),
            on_next=lambda: self._step_station(1),
            on_seek=self._seek_to,
            on_seek_relative=self._seek_relative,
            on_volume_changed=self._on_volume_changed,
            on_toggle_mute=self._toggle_mute,
            on_copy_track=self._copy_active_track,
            on_cancel_sleep=lambda: self._cancel_sleep_timer(restore_volume=True),
            on_play_station=self._play_station,
            on_toggle_favorite_station=self._toggle_favorite,
            on_play_contribution=self._play_contribution,
            on_toggle_queue=self._toggle_queue_item,
            is_in_queue=lambda cid: any(q.id == cid for q in self.topic_queue_store.items),
            on_play_podcast_show=self._play_podcast_show,
            on_toggle_favorite_podcast=self._toggle_favorite_podcast,
            on_expand_podcast_show=self._open_podcast_show,
            on_search_changed=self._on_widget_search_changed,
            on_search_submitted=self._on_widget_search_submitted,
            on_set_schedule_enabled=self._set_schedule_enabled,
            on_set_schedules_paused=self._set_schedules_paused,
            on_dismiss_podcast_error=self._clear_podcast_feed_error,
            on_snap_size=self._snap_widget_size,
            on_play_streaming=self._play_streaming_item,
            on_streaming_play_pause=self._mpris_play_pause,
            on_streaming_prev=self._mpris_prev,
            on_streaming_next=self._mpris_next,
            on_play_playlist=self._play_playlist,
            on_add_to_playlist=lambda c: self._yield_overlay_for_dialog(
                show_add_to_playlist_dialog(
                    None if self._overlay_mode else self._window,
                    self.playlists_store,
                    contribution=c,
                    on_changed=self._refresh_playlists_ui,
                    on_toast=lambda m: self._show_toast(m, 2500),
                )
            ),
            animations_enabled=bool(self.settings_store.get("widget_animations", True)),
            background_style=str(self.settings_store.get("widget_background", "none")),
            background_color=str(self.settings_store.get("widget_background_color", "rainbow")),
            bg_color=self.theme.colors.get("background", "#161924"),
            fg_color=self.theme.colors.get("foreground", "#e5eaf5"),
        )
        if self._widget_view:
            _wh = int(self.settings_store.get("widget_size", [380, 520])[1])
            self._widget_view_ctrl.set_viewport_height(_wh)
        self._widget_view_ctrl.set_visible(False)
        root.append(self._widget_view_ctrl)
        self._refresh_playlists_ui()

        # Undo bar for Clear Queue (sits right above NowPlayingBar)
        q_undo = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_undo.add_css_class("erm-undo-bar")
        q_undo.set_margin_start(12)
        q_undo.set_margin_end(12)
        q_undo.set_margin_bottom(4)
        q_undo.set_visible(False)
        q_undo_lbl = Gtk.Label(label="")
        q_undo_lbl.add_css_class("erm-station-meta")
        q_undo_lbl.set_xalign(0.0)
        q_undo_lbl.set_hexpand(True)
        q_undo_btn = Gtk.Button(label=_("Undo"))
        q_undo_btn.add_css_class("erm-btn")
        q_undo_btn.set_focus_on_click(False)
        q_undo_btn.connect("clicked", lambda _b: self._undo_clear_queue())
        q_undo_x = Gtk.Button(label="×")
        q_undo_x.add_css_class("erm-collapse-btn")
        q_undo_x.set_focus_on_click(False)
        q_undo_x.connect("clicked", lambda _b: self._dismiss_queue_undo())
        q_undo.append(q_undo_lbl)
        q_undo.append(q_undo_btn)
        q_undo.append(q_undo_x)
        self._queue_undo_bar = q_undo
        self._queue_undo_lbl = q_undo_lbl
        root.append(q_undo)

        # Persistent Bottom Now Playing Bar (stays visible across ALL pages!)
        self._now_bar = NowPlayingBar(
            on_toggle_play=self._toggle_play_pause,
            on_stop=self._stop_playback,
            on_toggle_favorite=self._toggle_active_favorite,
            on_focus_station=self._focus_active_station,
            on_surprise=self._surprise_me,
            on_volume_changed=self._on_volume_changed,
            on_toggle_mute=self._toggle_mute,
            on_prev=lambda: self._step_station(-1),
            on_next=lambda: self._step_station(1),
            on_prev_episode=lambda: self._step_queue(-1),
            on_next_episode=lambda: self._step_queue(1),
            on_retry=self._retry_active_station,
            on_copy_track=self._copy_active_track,
            on_toggle_scan=self._toggle_scan_mode,
            on_set_sleep_timer=self._set_sleep_timer,
            on_seek=self._seek_to,
            on_seek_relative=self._seek_relative,
            on_ask_ai=self._open_ask_ai_now_playing,
            on_open_queue=self._open_queue_panel,
        )
        root.append(self._now_bar)

        # The watcher reports the real window width, also when a tiling compositor gives
        # less than the content asks for; compact layouts switch on that width.
        self._width_watcher = WidthWatcher(root, self._on_window_width)
        if self._overlay_mode:
            backdrop = Gtk.Overlay()
            backdrop.add_css_class("erm-overlay-backdrop")
            backdrop.set_hexpand(True)
            backdrop.set_vexpand(True)
            backdrop.set_halign(Gtk.Align.FILL)
            backdrop.set_valign(Gtk.Align.FILL)
            backdrop.set_child(Gtk.Box())

            card_inner = Gtk.Overlay()
            card_inner.set_child(self._width_watcher)

            grip = Gtk.Image.new_from_icon_name("pan-down-symbolic")
            grip.add_css_class("erm-resize-grip")
            grip.set_pixel_size(14)
            grip.set_size_request(24, 24)
            grip.set_halign(Gtk.Align.END)
            grip.set_valign(Gtk.Align.END)
            grip.set_cursor_from_name("se-resize")
            grip.set_tooltip_text(_("Drag to resize · double-click for default size"))
            grip_click = Gtk.GestureClick()
            grip_click.connect("released", self._on_overlay_grip_click)
            grip.add_controller(grip_click)
            card_inner.add_overlay(grip)

            card_frame = _FixedOverlayCard(card_inner, *self._overlay_card_size)
            card_frame.add_css_class("erm-overlay-card")

            backdrop.add_overlay(card_frame)

            bg_click = Gtk.GestureClick()
            bg_click.connect("released", self._on_overlay_backdrop_click)
            backdrop.add_controller(bg_click)

            sizer = Gtk.GestureDrag()
            sizer.connect("drag-begin", self._on_overlay_resize_begin)
            sizer.connect("drag-update", self._on_overlay_resize_update)
            sizer.connect("drag-end", self._on_overlay_resize_end)
            backdrop.add_controller(sizer)

            self._overlay_backdrop = backdrop
            self._overlay_card = card_frame
            self._overlay_grip = grip
            win.set_child(backdrop)
            self._apply_overlay_card_size(*self._overlay_card_size)
        else:
            win.set_child(self._width_watcher)

        # Mouse button state: a divider move while a button is held is a user drag
        pointer = Gtk.EventControllerLegacy()
        pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        pointer.connect("event", self._on_window_pointer_event)
        win.add_controller(pointer)

        # Keyboard controller in CAPTURE phase so focused buttons never hijack Space/shortcuts
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        win.add_controller(key_ctrl)

        # Initial UI sync
        self._apply_skin_to_views()
        self._select_view(self._active_view_id, animate=False, keep_small=True)
        self._apply_layout_mode()

        self._select_category("all")
        self._refresh_favorites_ui()
        self._refresh_history_ui()
        self._refresh_songs_ui()
        self._refresh_queue_ui()
        self._update_catalog_info()
        self._sync_ai_ui()
        self._sync_ai_context()
        self._refresh_schedule_ui()

    def _build_shortcuts_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        hdr = Gtk.Label(label=_("KEYBOARD SHORTCUTS"))
        hdr.add_css_class("erm-section-title")
        hdr.set_xalign(0.0)
        box.append(hdr)

        pairs = [
            ("Space", _("Play / Pause")),
            ("S", _("Stop")),
            ("M", _("Mute / Unmute")),
            ("[  /  ]", _("Previous / Next station or episode")),
            ("R", _("Surprise me")),
            ("X", _("Toggle scan mode")),
            ("T", _("Sleep timer")),
            ("F", _("Favorite")),
            ("C", _("Copy song title")),
            ("1–9", _("Play favorite slot")),
            ("Ctrl+1", _("Explore")),
            ("Ctrl+2", _("Library")),
            ("Ctrl+3", _("Topics")),
            ("Ctrl+4", _("Schedule")),
            ("Ctrl+0", _("Ask AI")),
            ("/  ·  Ctrl+F", _("Search")),
            ("B", _("Toggle borders")),
            ("0  ·  Home", _("Reset view")),
            ("+  /  −", _("Zoom in / out")),
            ("Esc", _("Close panel or hide window")),
        ]
        for key_txt, desc_txt in pairs:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            k = Gtk.Label(label=key_txt)
            k.add_css_class("erm-kbd")
            k.set_xalign(0.5)
            d = Gtk.Label(label=desc_txt)
            d.add_css_class("erm-station-meta")
            d.set_xalign(0.0)
            d.set_hexpand(True)
            row.append(k)
            row.append(d)
            box.append(row)
        pop.set_child(box)
        return pop

    def _attach_map_hud(self, overlay: Gtk.Overlay) -> None:
        # Top-left HUD: station counter + offline retry chip + continent scope toggle
        tl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tl.set_halign(Gtk.Align.START)
        tl.set_valign(Gtk.Align.START)
        tl.set_margin_top(10)
        tl.set_margin_start(10)

        self._hud_count_lbl = Gtk.Label(label="")
        self._hud_count_lbl.add_css_class("erm-hud-pill")
        tl.append(self._hud_count_lbl)

        offline_btn = Gtk.Button(label=_("Offline · Retry"))
        offline_btn.add_css_class("erm-hud-btn")
        offline_btn.set_focus_on_click(False)
        offline_btn.set_tooltip_text(_("Could not reach Radio Browser — click to retry"))
        offline_btn.set_visible(False)
        offline_btn.connect("clicked", lambda _b: self._load_catalog_async(force_refresh=True))
        self._offline_btn = offline_btn
        tl.append(offline_btn)

        scope_btn = Gtk.Button(label=_("Continent only"))
        scope_btn.add_css_class("erm-hud-btn")
        scope_btn.set_focus_on_click(False)
        scope_btn.set_tooltip_text(_("Toggle between this continent's stations and all global stations"))
        scope_btn.connect("clicked", lambda _b: self._toggle_continent_scope())
        scope_btn.set_visible(False)
        self._scope_btn = scope_btn
        tl.append(scope_btn)
        overlay.add_overlay(tl)

        # Skins, borders, auto-rotate, day/night and 3D/2D/List now live in the Explore bar.
        self._skin_bar = None
        self._hud_right = None
        self._hud_hide_map_btn = None

        # Bottom-left HUD: Map attribution
        attr_strip = Gtk.Box()
        attr_strip.set_halign(Gtk.Align.FILL)
        attr_strip.set_valign(Gtk.Align.END)
        attr_strip.set_margin_bottom(8)
        attr_strip.set_margin_start(10)
        attr_strip.set_margin_end(78)
        attr_strip.set_can_target(False)  # clicks and drags reach the map
        attr = Gtk.Label(label="")
        attr.add_css_class("erm-attribution")
        attr.set_halign(Gtk.Align.START)
        attr.set_ellipsize(Pango.EllipsizeMode.END)
        attr_strip.append(attr)
        self._attr_lbl = attr
        overlay.add_overlay(attr_strip)

        # Bottom-right HUD: Zoom indicator + Zoom +, Zoom -, Reset View
        br = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        br.set_halign(Gtk.Align.END)
        br.set_valign(Gtk.Align.END)
        br.set_margin_bottom(12)
        br.set_margin_end(12)

        zoom_lbl = Gtk.Label(label="1.1×")
        zoom_lbl.add_css_class("erm-zoom-pill")
        zoom_lbl.set_halign(Gtk.Align.CENTER)
        self._zoom_lbl = zoom_lbl
        br.append(zoom_lbl)

        zin = Gtk.Button(label="+")
        zin.add_css_class("erm-hud-btn")
        zin.set_focus_on_click(False)
        zin.set_tooltip_text(_("Zoom in (+)"))
        zin.connect("clicked", lambda _b: self._zoom_in())
        br.append(zin)

        zout = Gtk.Button(label="−")
        zout.add_css_class("erm-hud-btn")
        zout.set_focus_on_click(False)
        zout.set_tooltip_text(_("Zoom out (-)"))
        zout.connect("clicked", lambda _b: self._zoom_out())
        br.append(zout)

        rst = Gtk.Button(label="⌖")
        rst.add_css_class("erm-hud-btn")
        rst.set_focus_on_click(False)
        rst.set_tooltip_text(_("Reset view (0)"))
        rst.connect("clicked", lambda _b: self._reset_current_view())
        br.append(rst)
        overlay.add_overlay(br)

    def _attach_preview_card(self, overlay: Gtk.Overlay) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.add_css_class("erm-preview-card")
        card.set_halign(Gtk.Align.CENTER)
        card.set_valign(Gtk.Align.END)
        card.set_margin_bottom(30)
        card.set_margin_start(14)
        card.set_margin_end(14)
        card.set_visible(False)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)
        name_lbl = Gtk.Label(label="")
        name_lbl.add_css_class("erm-station-name")
        name_lbl.set_use_markup(False)
        name_lbl.set_xalign(0.0)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_max_width_chars(34)
        meta_lbl = Gtk.Label(label="")
        meta_lbl.add_css_class("erm-station-meta")
        meta_lbl.set_use_markup(False)
        meta_lbl.set_xalign(0.0)
        meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        meta_lbl.set_max_width_chars(42)
        info.append(name_lbl)
        info.append(meta_lbl)
        card.append(info)

        play_btn = Gtk.Button(label=f"▶ {_('Play')}")
        play_btn.add_css_class("erm-btn")
        play_btn.add_css_class("accent")
        play_btn.set_focus_on_click(False)
        play_btn.set_valign(Gtk.Align.CENTER)
        play_btn.connect("clicked", lambda _b: self._play_preview_station())
        card.append(play_btn)

        fav_btn = Gtk.Button(label="☆")
        fav_btn.add_css_class("erm-icon-btn")
        fav_btn.set_focus_on_click(False)
        fav_btn.set_valign(Gtk.Align.CENTER)
        fav_btn.set_tooltip_text(_("Favorite"))
        fav_btn.connect("clicked", lambda _b: self._toggle_preview_favorite())
        card.append(fav_btn)

        menu_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        menu_wrap.set_valign(Gtk.Align.CENTER)
        menu_btn = Gtk.MenuButton()
        menu_btn.set_icon_name("view-more-symbolic")
        menu_btn.add_css_class("erm-icon-btn")
        menu_btn.set_focus_on_click(False)
        menu_btn.set_tooltip_text(_("More"))
        menu_btn.set_create_popup_func(self._populate_preview_menu)
        menu_wrap.append(menu_btn)
        card.append(menu_wrap)

        close_btn = Gtk.Button(label="×")
        close_btn.add_css_class("erm-collapse-btn")
        close_btn.set_focus_on_click(False)
        close_btn.set_valign(Gtk.Align.CENTER)
        close_btn.set_tooltip_text(_("Close"))
        close_btn.connect("clicked", lambda _b: self._dismiss_preview_card())
        card.append(close_btn)

        self._preview_card = card
        self._preview_name_lbl = name_lbl
        self._preview_meta_lbl = meta_lbl
        self._preview_fav_btn = fav_btn
        self._preview_menu_wrap = menu_wrap
        self._preview_menu_btn = menu_btn
        overlay.add_overlay(card)

    def _populate_preview_menu(self, btn: Gtk.MenuButton, *_args) -> None:
        st = self._preview_station
        if st is None:
            return
        btn.set_popover(build_station_popover(st, self._station_menu_actions()))

    def _on_map_station_clicked(self, station: RadioStation) -> None:
        if self._preview_station is not None and self._preview_station.uuid == station.uuid:
            self._play_and_focus_station(station)
            return
        self._show_preview_station(station)

    def _show_preview_station(self, station: RadioStation) -> None:
        self._preview_station = station
        if self._preview_name_lbl is not None:
            self._preview_name_lbl.set_text(station.display_name)
        if self._preview_meta_lbl is not None:
            parts = []
            if station.location_label:
                parts.append(station.location_label)
            if station.codec:
                parts.append(station.codec)
            if station.bitrate and station.bitrate > 0:
                parts.append(f"{station.bitrate} kbps")
            self._preview_meta_lbl.set_text(" · ".join(parts))
        self._update_preview_card_fav()
        if self._preview_card is not None:
            self._preview_card.set_visible(True)

    def _update_preview_card_fav(self) -> None:
        if self._preview_fav_btn is None or self._preview_station is None:
            return
        is_fav = self.favorites_store.is_favorite(self._preview_station.uuid)
        self._preview_fav_btn.set_label("★" if is_fav else "☆")
        if is_fav:
            self._preview_fav_btn.add_css_class("active")
        else:
            self._preview_fav_btn.remove_css_class("active")

    def _play_preview_station(self) -> None:
        if self._preview_station is not None:
            self._play_station(self._preview_station)

    def _toggle_preview_favorite(self) -> None:
        if self._preview_station is not None:
            self._toggle_favorite(self._preview_station)

    def _dismiss_preview_card(self) -> None:
        self._preview_station = None
        if self._preview_card is not None:
            self._preview_card.set_visible(False)

    # --- Layer-shell Overlay helpers (Widget Player & Mini-player) ---

    def _find_overlay_monitor(self) -> Gdk.Monitor | None:
        if not self._overlay_monitor_name:
            return None
        try:
            display = Gdk.Display.get_default()
            if display is None:
                return None
            monitors = display.get_monitors()
            if monitors is None:
                return None
            for i in range(monitors.get_n_items()):
                mon = monitors.get_item(i)
                if mon is not None and getattr(mon, "get_connector", lambda: None)() == self._overlay_monitor_name:
                    return mon
        except Exception:
            pass
        return None

    def _apply_overlay_monitor(self) -> None:
        if not self._overlay_mode or Gtk4LayerShell is None or self._window is None:
            return
        mon = self._find_overlay_monitor()
        if mon is not None:
            try:
                Gtk4LayerShell.set_monitor(self._window, mon)
            except Exception:
                pass

    def _overlay_monitor_size(self) -> tuple[int, int]:
        """Return logical (width, height) of the active monitor, or (1920, 1080)."""
        try:
            target = self._find_overlay_monitor()
            if target is not None:
                geo = target.get_geometry()
                if geo.width > 0 and geo.height > 0:
                    return (int(geo.width), int(geo.height))
            display = Gdk.Display.get_default()
            if display is not None:
                if self._window is not None:
                    surf = self._window.get_surface()
                    if surf is not None:
                        mon = display.get_monitor_at_surface(surf)
                        if mon is not None:
                            geo = mon.get_geometry()
                            if geo.width > 0 and geo.height > 0:
                                return (int(geo.width), int(geo.height))
                monitors = display.get_monitors()
                if monitors is not None and monitors.get_n_items() > 0:
                    mon = monitors.get_item(0)
                    if mon is not None:
                        geo = mon.get_geometry()
                        if geo.width > 0 and geo.height > 0:
                            return (int(geo.width), int(geo.height))
        except Exception:
            pass
        return (1920, 1080)

    def _overlay_size_bounds(self) -> tuple[int, int, int, int]:
        mon_w, mon_h = self._overlay_monitor_size()
        min_w, min_h = (320, 360) if self._small_view else (300, 110)
        max_w = max(min_w, mon_w - 2 * OVERLAY_GAP)
        max_h = max(min_h, mon_h - 2 * OVERLAY_GAP)
        return (min_w, min_h, max_w, max_h)

    def _position_overlay_card(self) -> None:
        if not self._overlay_mode or self._overlay_card is None:
            return
        mon_w, mon_h = self._overlay_monitor_size()
        w, h = self._overlay_card_size
        halign, valign, ms, me, mt, mb = compute_overlay_margins(
            w, h, mon_w, mon_h, self._overlay_anchor, gap=OVERLAY_GAP
        )
        self._overlay_halign = halign
        self._overlay_valign = valign
        self._overlay_card.set_halign(Gtk.Align.START if halign == "start" else Gtk.Align.END)
        self._overlay_card.set_valign(Gtk.Align.START if valign == "start" else Gtk.Align.END)
        self._overlay_card.set_margin_start(ms)
        self._overlay_card.set_margin_end(me)
        self._overlay_card.set_margin_top(mt)
        self._overlay_card.set_margin_bottom(mb)
        if self._overlay_grip is not None:
            grip_end_x = halign != "end"
            grip_end_y = valign != "end"
            self._overlay_grip.set_halign(Gtk.Align.END if grip_end_x else Gtk.Align.START)
            self._overlay_grip.set_valign(Gtk.Align.END if grip_end_y else Gtk.Align.START)
            if grip_end_x and grip_end_y:
                cursor = "se-resize"
            elif not grip_end_x and grip_end_y:
                cursor = "sw-resize"
            elif grip_end_x and not grip_end_y:
                cursor = "ne-resize"
            else:
                cursor = "nw-resize"
            self._overlay_grip.set_cursor_from_name(cursor)

    def _apply_overlay_card_size(self, w: int, h: int, *, save: bool = False) -> None:
        if not self._overlay_mode or self._overlay_card is None:
            return
        min_w, min_h, max_w, max_h = self._overlay_size_bounds()
        cw = max(min_w, min(int(w), max_w))
        ch = max(min_h, min(int(h), max_h))
        self._overlay_card_size = (cw, ch)
        if isinstance(self._overlay_card, _FixedOverlayCard):
            self._overlay_card.set_target_size(cw, ch)
        else:
            self._overlay_card.set_size_request(cw, ch)
        self._position_overlay_card()
        if self._widget_view and self._widget_view_ctrl is not None:
            self._widget_view_ctrl.set_viewport_height(ch)
        if save:
            self.settings_store.set("widget_size", [cw, ch])

    @staticmethod
    def _widget_is_descendant(widget: Gtk.Widget | None, ancestor: Gtk.Widget | None) -> bool:
        cur = widget
        while cur is not None:
            if cur is ancestor:
                return True
            cur = cur.get_parent()
        return False

    def _on_overlay_backdrop_click(self, _gesture: Gtk.GestureClick, _n_press: int, x: float, y: float) -> None:
        if self._overlay_just_resized:
            self._overlay_just_resized = False
            return
        if self._overlay_backdrop is None or self._overlay_card is None:
            return
        picked = self._overlay_backdrop.pick(x, y, Gtk.PickFlags.DEFAULT)
        if not self._widget_is_descendant(picked, self._overlay_card):
            self._hide_window()

    def _on_overlay_grip_click(self, _gesture: Gtk.GestureClick, n_press: int, _x: float, _y: float) -> None:
        if n_press == 2:
            self._apply_overlay_card_size(*OVERLAY_DEFAULT_SIZE, save=True)
            self._overlay_just_resized = True

    def _on_overlay_resize_begin(self, gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        if self._overlay_backdrop is None or self._overlay_grip is None:
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        picked = self._overlay_backdrop.pick(x, y, Gtk.PickFlags.DEFAULT)
        if not self._widget_is_descendant(picked, self._overlay_grip):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        self._overlay_resizing = True
        self._overlay_resize_origin = self._overlay_card_size

    def _on_overlay_resize_update(self, _gesture: Gtk.GestureDrag, dx: float, dy: float) -> None:
        if not self._overlay_resizing:
            return
        ow, oh = self._overlay_resize_origin
        nw = ow - int(dx) if self._overlay_halign == "end" else ow + int(dx)
        nh = oh - int(dy) if self._overlay_valign == "end" else oh + int(dy)
        self._apply_overlay_card_size(nw, nh, save=False)

    def _on_overlay_resize_end(self, _gesture: Gtk.GestureDrag, _dx: float, _dy: float) -> None:
        if not self._overlay_resizing:
            return
        self._overlay_resizing = False
        self._overlay_just_resized = True
        self._save_window_geometry()
        GLib.idle_add(self._clear_overlay_just_resized)

    def _clear_overlay_just_resized(self) -> bool:
        self._overlay_just_resized = False
        return False

    def _begin_overlay_dialog_yield(self) -> bool:
        """Temporarily hide the layer-shell overlay while a modal dialog or FileDialog is open."""
        if not self._overlay_mode or self._window is None:
            return False
        self._overlay_dialog_depth += 1
        if self._window.get_visible():
            self._window.set_visible(False)
        return True

    def _end_overlay_dialog_yield(self) -> None:
        if self._overlay_dialog_depth <= 0:
            return
        self._overlay_dialog_depth -= 1
        if self._overlay_dialog_depth == 0 and self._overlay_mode and self._window is not None and self._window_visible:
            self._window.set_visible(True)
            self._window.present()

    def _yield_overlay_for_dialog(self, dlg: Gtk.Window | None) -> Gtk.Window | None:
        """Hide layer-shell overlay while a separate Gtk.Window dialog is open so it isn't covered."""
        if not self._overlay_mode or dlg is None or self._window is None:
            return dlg
        if self._begin_overlay_dialog_yield():
            done = {"ended": False}

            def _restore(*_args) -> None:
                if not done["ended"]:
                    done["ended"] = True
                    self._end_overlay_dialog_yield()

            dlg.connect("destroy", _restore)
        return dlg

    # --- Window show/hide/close ---

    def _show_window(self) -> None:
        if self._window is None:
            return
        self._window_visible = True
        self._window_ever_shown = True
        self._cancel_quit_when_idle()
        if self._overlay_mode:
            self._apply_overlay_card_size(*self._overlay_card_size)
            if self._overlay_dialog_depth > 0:
                self._sync_view_tickers()
                self._sync_mpris_polling()
                return
        self._window.set_visible(True)
        self._window.present()
        self._sync_view_tickers()
        self._sync_mpris_polling()
        if self._deferred_loads:
            self._deferred_loads = False
            self._load_catalog_async(force_refresh=False)
            self._refresh_ai_helpers_async()
        if self._page == "schedule":
            self._refresh_schedule_ui()

    def _save_window_geometry(self) -> None:
        if self._window is None:
            return
        if self._overlay_mode:
            w, h = self._overlay_card_size
        else:
            w, h = self._window.get_width(), self._window.get_height()
        if self._widget_view:
            if w >= 300 and h >= 110:
                self.settings_store.set("widget_size", [w, h])
        elif self._small_view:
            if w >= 320 and h >= 360:
                self.settings_store.set("widget_size", [w, h])
        elif not self._return_to_widget_after_overlay:
            if w >= 560 and h >= 420:
                self.settings_store.set("window_size", [w, h])

    def _on_window_height_changed(self) -> None:
        if not self._widget_view or self._window is None or self._widget_view_ctrl is None:
            return
        if self._overlay_mode:
            h = int(self._overlay_card_size[1])
        else:
            h = int(self._window.get_height() or self._window.get_default_size()[1])
        if h > 0:
            self._widget_view_ctrl.set_viewport_height(h)

    def _snap_widget_size(self, w: int, h: int) -> None:
        if self._overlay_mode:
            self._apply_overlay_card_size(int(w), int(h), save=True)
            return
        if self._widget_view_ctrl is not None:
            self._widget_view_ctrl.set_viewport_height(int(h))
        if self._window is not None:
            self._window.set_default_size(int(w), int(h))
        self.settings_store.set("widget_size", [int(w), int(h)])

    def _sync_mpris_polling(self) -> None:
        want = bool(
            self._window_visible
            and (self._widget_view or self._active_view_id == "music")
            and (bool(self.settings_store.get("mpris_bridge", True)) or self.spotify_client.is_connected())
        )
        if want and self._mpris_poll_id == 0:
            self._poll_mpris_async()
            self._mpris_poll_id = GLib.timeout_add_seconds(5, self._on_mpris_poll_tick)
        elif not want and self._mpris_poll_id != 0:
            GLib.source_remove(self._mpris_poll_id)
            self._mpris_poll_id = 0

    def _on_mpris_poll_tick(self) -> bool:
        if not (
            self._window_visible
            and (self._widget_view or self._active_view_id == "music")
            and (bool(self.settings_store.get("mpris_bridge", True)) or self.spotify_client.is_connected())
        ):
            self._mpris_poll_id = 0
            return False
        self._poll_mpris_async()
        return True

    def _hide_window(self) -> None:
        if self._window is None:
            return
        self._save_window_geometry()
        self._window_visible = False
        self._sync_view_tickers()
        self._sync_mpris_polling()
        self._window.set_visible(False)

    def _on_close_request(self, _win) -> bool:
        self._hide_window()
        return True

    def _quit_completely(self) -> None:
        self._save_window_geometry()
        if self._cols_save_id:
            GLib.source_remove(self._cols_save_id)
            self._save_column_widths()
        if self._queue_undo_timer_id:
            GLib.source_remove(self._queue_undo_timer_id)
            self._queue_undo_timer_id = 0
        self._window_visible = False
        self._cancel_sleep_timer(restore_volume=False)
        if hasattr(self, "_cancel_streaming_stop"):
            self._cancel_streaming_stop()
        self._stop_scan_mode()
        self._flush_timer_sync()
        self._stop_schedule_watch()
        self._shutdown_ask_ai()
        self._sync_view_tickers()
        if self.mpris is not None:
            self.mpris.dispose()
        self.player.dispose()
        self.tile_fetcher.shutdown()
        pidfile.write_status({"running": False, "playing": False, "connecting": False})
        pidfile.remove_if_own()
        self.release()
        self.quit()

    def _is_map_hidden(self) -> bool:
        return bool(self.settings_store.get("hide_map", False))

    def _is_non_geo_view(self, view_id: str | None = None) -> bool:
        vid = self._active_view_id if view_id is None else view_id
        return vid in ("library", "topics", "ask_ai", "music")

    def _sync_view_tickers(self) -> None:
        if self._globe is None or self._osm_map is None:
            return
        is_non_geo = self._is_non_geo_view()
        view = view_from_id(self._active_view_id)
        active_explore = (
            self._window_visible
            and self._page == "explore"
            and not is_non_geo
            and not self._small_view
            and not self._widget_view
            and not self._is_map_hidden()
        )
        self._globe.set_active_visible(active_explore and view.is_globe)
        self._osm_map.set_active_visible(active_explore and not view.is_globe)
        if self._now_bar is not None:
            self._now_bar.set_window_visible(self._window_visible)
        if self._widget_view_ctrl is not None:
            self._widget_view_ctrl.set_window_visible(self._window_visible and self._widget_view)

    # --- Views, Nav Rail, Explore Mode, Skins, Borders ---

    def _open_explore(self) -> None:
        self._page = "explore"
        self._settings_open = False
        self._select_view(self._last_map_view_id)

    def _set_explore_mode(self, mode: str) -> None:
        self._page = "explore"
        self._settings_open = False
        if mode == "atlas":
            self.settings_store.set("hide_map", False)
            self._select_view("atlas")
        elif mode == "world":
            self.settings_store.set("hide_map", False)
            self._select_view(self._last_2d_view_id or "world")
        elif mode == "list":
            self.settings_store.set("hide_map", True)
            self._select_view(self._last_map_view_id)

    def _select_region(self, region_id: str) -> None:
        rid = view_from_id(region_id).id
        if rid != "atlas":
            self._last_2d_view_id = rid
        self.settings_store.set("hide_map", False)
        self._page = "explore"
        self._settings_open = False
        self._select_view(rid)

    def _set_right_panel(self, mode: str) -> None:
        if mode not in ("", "stations", "queue"):
            mode = ""
        self._right_panel_mode = mode
        if mode == "stations":
            self.settings_store.set("drawer_open", True)
        elif mode == "":
            self.settings_store.set("drawer_open", False)
        self._apply_layout_mode()


    def _open_queue_panel(self) -> None:
        if self._small_view:
            self._set_small_tab("queue" if self._small_tab != "queue" else "favorites")
            return
        if self._right_panel_mode == "queue":
            self._set_right_panel("")
        else:
            self._set_right_panel("queue")

    def _close_queue_panel(self) -> None:
        if self._small_view:
            self._set_small_tab("favorites")
            return
        self._set_right_panel("")

    def _set_small_tab(self, tab: str) -> None:
        if tab not in ("favorites", "stations", "queue"):
            tab = "favorites"
        self._small_tab = tab
        self._small_show_stations = tab == "stations"
        self._apply_layout_mode()


    def _select_view(
        self,
        view_id: str,
        *,
        animate: bool = True,
        keep_settings: bool = False,
        keep_small: bool = False,
    ) -> None:
        if self._settings_open and not keep_settings:
            self._page = "explore"
            self._settings_open = False
        if not keep_small and self._small_view and (self._is_non_geo_view(view_id) or not keep_settings):
            if self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                extra = ["--tab", view_id] if self._is_non_geo_view(view_id) else None
                self._relaunch_for_view_mode("full", extra_args=extra)
                return
            self._small_view = False

        self._dismiss_preview_card()

        if self._is_non_geo_view(view_id):
            if view_id == "ask_ai" and not self._ai_enabled_effective():
                return
            self._active_view_id = view_id
            self._selected_cluster = None
            if view_id == "ask_ai":
                self._sync_ai_context()
            elif view_id == "music":
                self._sync_mpris_polling()
                if self._streaming_view is not None:
                    self._streaming_view.refresh_all()
            self.settings_store.set("last_view", view_id)
            self._apply_layout_mode()

            return

        view = view_from_id(view_id)
        self._active_view_id = view.id
        self._last_map_view_id = view.id
        if not view.is_globe:
            self._last_2d_view_id = view.id
        self._selected_cluster = None

        if self._map_stack is not None:
            self._map_stack.set_visible_child_name("atlas" if view.is_globe else "map")

        if self._osm_map is not None and not view.is_globe:
            if animate:
                self._osm_map.fly_to(view.center_lat, view.center_lon, zoom=view.osm_zoom, duration=0.52)
            else:
                self._osm_map.center_lat = view.center_lat
                self._osm_map.center_lon = view.center_lon
                self._osm_map.zoom = view.osm_zoom
                self._osm_map.queue_draw()

        if self._scope_btn is not None:
            self._scope_btn.set_visible(view.id in CONTINENT_IDS)
            self._update_scope_btn()

        self.settings_store.set("last_view", view.id)
        self._apply_layout_mode()

        self._update_attribution()
        self._update_zoom_pill()
        self._apply_filters()

    def _select_skin(self, skin_id: str) -> None:
        self.settings_store.set("skin", skin_id)
        self._apply_skin_to_views()

    def _apply_skin_to_views(self) -> None:
        skin = self._current_skin()
        accent = self.theme.accent
        is_dark = self.theme.is_dark

        for sid, btn in self._skin_buttons.items():
            if sid == skin.id:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

        for sid, mbtn in self._skin_menu_buttons.items():
            sk_label = _(next(s.label_key for s in MAP_SKINS if s.id == sid))
            if sid == skin.id:
                mbtn.set_label(f"✓ {sk_label}")
                mbtn.add_css_class("accent")
            else:
                mbtn.set_label(sk_label)
                mbtn.remove_css_class("accent")

        if self._map_opts_btn is not None:
            self._map_opts_btn.set_label(f"🗺 {_('Map options')}")

        if self._globe is not None:
            self._globe.set_skin_and_theme(skin, accent, is_dark)
        if self._osm_map is not None:
            self._osm_map.set_skin_and_theme(skin, accent, is_dark)
        if self._widget_view_ctrl is not None:
            self._widget_view_ctrl.apply_theme(
                accent=accent,
                green=self.theme.green,
                red=self.theme.colors.get("red", "#e06c75"),
                bg=self.theme.colors.get("background", "#161924"),
                fg=self.theme.colors.get("foreground", "#e5eaf5"),
            )
        if self._now_bar is not None:
            self._now_bar.set_equalizer_color(self.theme.green)
        self._update_attribution()
        self._refresh_toggle_buttons()

    def _update_skin_hud_mode(self, center_width: int | None = None) -> None:
        if self._hud_right is None:
            if self._hud_count_lbl is not None:
                self._hud_count_lbl.set_visible(True)
            return
        if self._skin_bar is None or self._skin_menu_btn is None:
            return
        w = center_width
        if w is None or w <= 0:
            w = self._map_overlay.get_width() if self._map_overlay is not None else 0
        wide = w >= 860
        self._skin_bar.set_visible(wide)
        self._skin_menu_btn.set_visible(not wide)
        self._fit_hud_count(w)

    def _fit_hud_count(self, map_width: int) -> None:
        """Hide the station-count pill when it would run under the right-hand HUD
        (the count is also in the station list header)."""
        lbl, tr = self._hud_count_lbl, self._hud_right
        if lbl is None or tr is None or map_width <= 0:
            return
        count_w = lbl.create_pango_layout(lbl.get_text()).get_pixel_size()[0] + 28
        scope_w = 0
        if self._scope_btn is not None and self._scope_btn.get_visible():
            scope_w = self._scope_btn.measure(Gtk.Orientation.HORIZONTAL, -1)[1] + 6
        right_w = tr.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
        margins = 10 + 10 + 12  # outer margins + a gap between the two groups
        lbl.set_visible(count_w + scope_w + right_w + margins <= map_width)
        # Still too narrow for both groups side by side: put the right group on a second row
        second_row = scope_w > 0 and scope_w + right_w + margins > map_width
        row_h = self._scope_btn.measure(Gtk.Orientation.VERTICAL, -1)[1] if second_row else 0
        tr.set_margin_top(10 + (row_h + 6 if second_row else 0))

    def _update_attribution(self) -> None:
        if self._attr_lbl is None:
            return
        view = view_from_id(self._active_view_id)
        if view.is_globe:
            self._attr_lbl.set_text("Natural Earth (Public Domain) · Radio Browser")
        else:
            self._attr_lbl.set_text(self._current_skin().attribution)

    def _toggle_borders(self) -> None:
        new_val = not bool(self.settings_store.get("show_borders", True))
        self.settings_store.set("show_borders", new_val)
        if self._osm_map is not None:
            self._osm_map.set_show_borders(new_val)
        self._refresh_toggle_buttons()

    def _toggle_auto_rotate(self) -> None:
        new_val = not bool(self.settings_store.get("auto_rotate", True))
        self.settings_store.set("auto_rotate", new_val)
        if self._globe is not None:
            self._globe.set_auto_rotate(new_val)
        self._refresh_toggle_buttons()

    def _toggle_day_night(self) -> None:
        new_val = not bool(self.settings_store.get("day_night", True))
        self.settings_store.set("day_night", new_val)
        if self._globe is not None:
            self._globe.set_day_night(new_val)
        self._refresh_toggle_buttons()

    def _toggle_continent_scope(self) -> None:
        self._continent_filter_only = not self._continent_filter_only
        self._update_scope_btn()
        self._apply_filters()

    def _update_scope_btn(self) -> None:
        if self._scope_btn is None:
            return
        view = view_from_id(self._active_view_id)
        if self._continent_filter_only:
            self._scope_btn.set_label(_("{0} only").format(_(view.label_key)))
            self._scope_btn.add_css_class("active")
        else:
            self._scope_btn.set_label(_("All world"))
            self._scope_btn.remove_css_class("active")

    def _refresh_toggle_buttons(self) -> None:
        show_borders = bool(self.settings_store.get("show_borders", True))
        auto_rotate = bool(self.settings_store.get("auto_rotate", True))
        day_night = bool(self.settings_store.get("day_night", True))
        if self._borders_btn is not None:
            if show_borders:
                self._borders_btn.add_css_class("active")
            else:
                self._borders_btn.remove_css_class("active")
        if self._rotate_btn is not None:
            if auto_rotate:
                self._rotate_btn.add_css_class("active")
            else:
                self._rotate_btn.remove_css_class("active")
        if self._day_night_btn is not None:
            if day_night:
                self._day_night_btn.add_css_class("active")
            else:
                self._day_night_btn.remove_css_class("active")
        if self._fav_toggle_btn is not None and self._favorites_panel is not None:
            if self._favorites_panel.get_visible():
                self._fav_toggle_btn.add_css_class("active")
            else:
                self._fav_toggle_btn.remove_css_class("active")
        if self._drawer_toggle_btn is not None:
            drawer_active = self._right_panel_mode == "stations" and not self._is_map_hidden()
            if drawer_active:
                self._drawer_toggle_btn.add_css_class("active")
            else:
                self._drawer_toggle_btn.remove_css_class("active")
        if self._small_view_btn is not None:
            if self._small_view:
                self._small_view_btn.add_css_class("active")
                self._small_view_btn.set_tooltip_text(_("Expand to full view"))
            else:
                self._small_view_btn.remove_css_class("active")
                self._small_view_btn.set_tooltip_text(
                    _("Mini-player · Set as startup default in Settings › Window & Interface")
                )
        # Nav rail active highlight
        active_nav = "explore"
        if self._page == "settings":
            active_nav = "settings"
        elif self._page == "schedule":
            active_nav = "schedule"
        elif self._active_view_id in ("library", "topics", "ask_ai", "music"):
            active_nav = self._active_view_id
        for nav_id, (btn, _icon, _lbl) in self._nav_buttons.items():
            if nav_id == active_nav:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        # Explore mode pills: 3D Globe | 2D Map | List
        hide_map = self._is_map_hidden()
        view = view_from_id(self._active_view_id)
        active_mode = "list" if hide_map else ("atlas" if view.is_globe else "world")
        for mid, mb in self._mode_buttons.items():
            if mid == active_mode:
                mb.add_css_class("active")
            else:
                mb.remove_css_class("active")
        # Region dropdown label and checkmark
        region_id = self._last_2d_view_id if self._last_2d_view_id != "atlas" else "world"
        if not view.is_globe:
            region_id = view.id
        if self._region_btn is not None:
            self._region_btn.set_label(_(view_from_id(region_id).label_key))
        for rid, rb in self._region_menu_buttons.items():
            lbl = _(view_from_id(rid).label_key)
            if rid == region_id:
                rb.set_label(f"✓ {lbl}")
                rb.add_css_class("accent")
            else:
                rb.set_label(lbl)
                rb.remove_css_class("accent")
        # Small-view tab buttons
        for sid, sb in self._small_tab_buttons.items():
            if sid == self._small_tab:
                sb.add_css_class("active")
            else:
                sb.remove_css_class("active")
        # Checkmarks for Map options toggle items
        if self._borders_btn is not None:
            self._borders_btn.set_label(f"{'✓ ' if show_borders else ''}{_('Borders')}")
        if self._rotate_btn is not None:
            self._rotate_btn.set_label(f"{'✓ ' if auto_rotate else ''}{_('Auto-rotate')}")
        if self._day_night_btn is not None:
            self._day_night_btn.set_label(f"{'✓ ' if day_night else ''}{_('Live Day/Night terminator')}")
        if self._settings_page is not None:
            self._settings_page.sync_toggles(
                skin_id=str(self.settings_store.get("skin", "auto")),
                show_borders=show_borders,
                auto_rotate=auto_rotate,
                day_night=day_night,
                hide_map=hide_map,
            )

    def _on_zoom_changed(self, _zoom: float) -> None:
        self._update_zoom_pill()

    def _update_zoom_pill(self) -> None:
        if self._zoom_lbl is None:
            return
        view = view_from_id(self._active_view_id)
        if view.is_globe and self._globe is not None:
            self._zoom_lbl.set_text(f"{self._globe.camera.zoom:.1f}×")
        elif self._osm_map is not None:
            self._zoom_lbl.set_text(f"z{int(round(self._osm_map.zoom))}")

    def _show_toast(self, message: str, duration_ms: int = 2200) -> None:
        if self._toast_lbl is None:
            return
        if self._toast_timer_id:
            GLib.source_remove(self._toast_timer_id)
            self._toast_timer_id = 0
        self._toast_lbl.set_text(message)
        self._toast_lbl.set_visible(True)
        self._toast_timer_id = GLib.timeout_add(duration_ms, self._hide_toast)

    def _hide_toast(self) -> bool:
        self._toast_timer_id = 0
        if self._toast_lbl is not None:
            self._toast_lbl.set_visible(False)
        return False

    def _copy_to_clipboard(self, text: str, feedback: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        display = Gdk.Display.get_default()
        if display is not None:
            try:
                display.get_clipboard().set(cleaned)
                self._show_toast(feedback)
            except Exception:
                pass

    def _copy_active_track(self) -> None:
        snap = self._last_snapshot
        if snap.station is None:
            return
        text = snap.stream_title or snap.station.display_name
        self._copy_to_clipboard(text, _("Copied: {0}").format(text[:48]))

    def _copy_stream_url(self, station: RadioStation) -> None:
        if is_safe_stream_url(station.stream_url):
            self._copy_to_clipboard(station.stream_url, _("Stream URL copied"))

    def _zoom_in(self) -> None:
        view = view_from_id(self._active_view_id)
        if view.is_globe and self._globe is not None:
            self._globe.zoom_by(1.28)
        elif self._osm_map is not None:
            self._osm_map.zoom_by(1.0)
        self._update_zoom_pill()

    def _zoom_out(self) -> None:
        view = view_from_id(self._active_view_id)
        if view.is_globe and self._globe is not None:
            self._globe.zoom_by(1.0 / 1.28)
        elif self._osm_map is not None:
            self._osm_map.zoom_by(-1.0)
        self._update_zoom_pill()

    def _reset_current_view(self) -> None:
        view = view_from_id(self._active_view_id)
        self._selected_cluster = None
        if view.is_globe and self._globe is not None:
            self._globe.reset_view()
        elif self._osm_map is not None:
            self._osm_map.fly_to(view.center_lat, view.center_lon, zoom=view.osm_zoom, duration=0.5)
        self._update_zoom_pill()
        self._refresh_drawer()

    # --- Catalog, Search & Filters ---

    def _load_catalog_async(self, *, force_refresh: bool) -> None:
        if self._catalog_loading:
            return
        self._catalog_loading = True
        self._catalog_offline = False
        if self._offline_btn is not None:
            self._offline_btn.set_visible(False)
        self._update_catalog_info()

        def worker() -> None:
            completed = False
            got_any_online = False
            try:
                seeds = build_seed_stations()
                if not force_refresh:
                    cached, fresh = self.catalog_client.load_cached_catalog(allow_stale=True)
                    if cached:
                        got_any_online = True
                        merged = merge_stations(cached, seeds)
                        GLib.idle_add(
                            self._on_catalog_loaded,
                            merged,
                            _("Cached directory"),
                            fresh,
                            False,
                        )
                        if fresh:
                            completed = True
                            return
                live = self.catalog_client.fetch_world_catalog()
                if live:
                    got_any_online = True
                    merged = merge_stations(live, seeds)
                    GLib.idle_add(self._on_catalog_loaded, merged, _("Live directory"), True, False)
                    completed = True
            except Exception:
                pass
            finally:
                if not completed:
                    GLib.idle_add(self._on_catalog_loaded, None, None, True, not got_any_online)

        threading.Thread(target=worker, name="catalog-loader", daemon=True).start()

    def _on_catalog_loaded(
        self,
        stations: list[RadioStation] | None,
        source: str | None,
        done: bool,
        offline: bool = False,
    ) -> bool:
        if done:
            self._catalog_loading = False
            self._catalog_offline = bool(offline)
        if stations is not None and source is not None:
            self._all_stations = stations
            self._catalog_source = source
            self._selected_cluster = None
        if self._offline_btn is not None:
            self._offline_btn.set_visible(self._catalog_offline)
        self._apply_filters()
        self._update_catalog_info()
        return False

    def _update_catalog_info(self) -> None:
        if self._settings_page is not None:
            self._settings_page.set_catalog_info(
                len(self._all_stations), self._catalog_source, self._catalog_loading
            )
        self._refresh_guides_ui()

    # --- Settings › Programme guides & stations (radio/guides.py; network only on these clicks) ---

    @property
    def guide_updater(self) -> GuideUpdater:
        upd = getattr(self, "_guide_updater", None)
        if upd is None:
            upd = self._guide_updater = GuideUpdater()
        return upd

    def _build_guides_section(self) -> GuidesSection:
        self._guide_row_state: dict[str, dict[str, Any]] = {}
        self._guides_cancel_ev: threading.Event | None = None
        self._guides_section = GuidesSection(
            on_check=self._guides_check,
            on_update_all=lambda: self._guides_update(list(GUIDE_CONTINENTS)),
            on_update=lambda cid: self._guides_update([cid]),
            on_cancel=self._guides_cancel,
            on_toggle=self._guides_toggle,
            tz=local_zone(),
        )
        GLib.idle_add(lambda: (self._refresh_guides_ui(), False)[1])
        return self._guides_section

    def _refresh_guides_ui(self) -> None:
        section = getattr(self, "_guides_section", None)
        if section is None:
            return
        stations: dict[str, int] = {}
        for st in self._all_stations:
            cid = continent_for_station(st.country_code, st.lat, st.lon)
            stations[cid] = stations.get(cid, 0) + 1
        guides_n: dict[str, int] = {}
        try:
            reg = self.programme_service.registry
            for rs in reg.stations:
                cid = rs.continent
                guides_n[cid] = guides_n.get(cid, 0) + 1
        except Exception:
            pass
        try:
            status = self.guide_updater.status()
        except OSError:
            status = {}
        for cid in GUIDE_CONTINENTS:
            st = status.get(cid, {})
            live = self._guide_row_state.get(cid, {})
            section.set_row(ContinentRow(
                id=cid, stations=stations.get(cid, 0), guides=guides_n.get(cid, 0),
                updated_at=max(st.get("updated_at", 0), st.get("stations_updated_at", 0)),
                enabled=st.get("enabled", True), available=st.get("update_available"),
                busy=bool(live.get("busy")), progress=live.get("progress", ""), error=live.get("error", "")))

    def _set_guide_row(self, cid: str, values: dict[str, Any]) -> bool:
        self._guide_row_state.setdefault(cid, {}).update(values)
        self._refresh_guides_ui()
        return False

    def _guides_running(self) -> bool:
        return self._guides_cancel_ev is not None

    def _guides_check(self) -> None:
        if self._guides_running():
            return
        cancel = self._guides_cancel_ev = threading.Event()
        self._guides_section.set_busy(True, _("Checking for updates…"))
        updater = self.guide_updater

        def worker() -> str:
            index = updater.fetch_index(cancel)
            return _("List version {0} ({1})").format(index.version, index.generated or "?")

        def done(result: Any, error: BaseException | None) -> None:
            GLib.idle_add(self._guides_finished, result if error is None else self._guide_error_line(error))

        run_in_background(worker, done)

    def _guide_error_line(self, error: BaseException) -> str:
        from .guides_section import error_text
        code = error.code if isinstance(error, GuideError) else "offline"
        return "" if code == "cancelled" else error_text(code)

    def _guides_update(self, cids: list[str]) -> None:
        if self._guides_running() or not cids:
            return
        cancel = self._guides_cancel_ev = threading.Event()
        self._guides_section.set_busy(True, "")
        updater = self.guide_updater
        client = self.catalog_client
        snapshot = list(self._all_stations)
        for cid in cids:
            self._guide_row_state[cid] = {"busy": False, "progress": "", "error": ""}

        def post(cid: str, **values: Any) -> None:
            GLib.idle_add(self._set_guide_row, cid, values)

        def worker() -> str:
            index, index_err = None, ""
            try:
                index = updater.fetch_index(cancel)
            except GuideError as err:
                index_err = err.code
            if index_err == "offline":         # no network: do not walk ~240 countries into timeouts
                for cid in cids:
                    post(cid, busy=False, progress="", error="offline")
                return ""
            for cid in cids:
                if cancel.is_set():
                    break
                name = continent_name(cid)
                post(cid, busy=True, progress=_("{0}: guide list…").format(name), error="")
                err = index_err
                if index is not None:
                    try:
                        updater.update(cid, index=index, cancel=cancel)
                    except GuideError as e:
                        err = e.code
                if err == "cancelled" or cancel.is_set():
                    post(cid, busy=False, progress="")
                    break

                def progress(done_n: int, total: int, cid: str = cid, name: str = name) -> None:
                    post(cid, progress=_("{0}: stations {1}/{2}…").format(name, done_n, total))

                fresh = client.fetch_continent(cid, progress=progress, cancel=cancel)
                if fresh and not cancel.is_set():
                    base, _fresh = client.load_cached_catalog(allow_stale=True)
                    merged = merge_continent(base or snapshot, fresh, cid)
                    client.save_cached_catalog(merged)
                    try:
                        updater.mark_stations_updated(cid)
                    except GuideError:
                        pass
                    GLib.idle_add(self._on_catalog_loaded, merge_stations(merged, build_seed_stations()),
                                  _("Live directory"), False, False)
                elif not cancel.is_set():
                    err = err or "stations"
                post(cid, busy=False, progress="", error=err)
            return ""

        def done(_result: Any, error: BaseException | None) -> None:
            GLib.idle_add(self._guides_finished, "" if error is None else self._guide_error_line(error))

        run_in_background(worker, done)

    def _guides_finished(self, text: str) -> bool:
        self._guides_cancel_ev = None
        for state in self._guide_row_state.values():
            state["busy"] = False
            state["progress"] = ""
        if getattr(self, "_guides_section", None) is not None:
            self._guides_section.set_busy(False, text)
        self._refresh_guides_ui()
        return False

    def _guides_cancel(self) -> None:
        if self._guides_cancel_ev is not None:
            self._guides_cancel_ev.set()
            if getattr(self, "_guides_section", None) is not None:
                self._guides_section.set_busy(True, _("Cancelling…"))

    def _guides_toggle(self, cid: str, enabled: bool) -> None:
        try:
            self.guide_updater.set_enabled(cid, enabled)
        except GuideError:
            self._show_toast(_("The list could not be saved."))
        self._refresh_guides_ui()

    def _select_category(self, category_id: str) -> None:
        self._active_category = category_from_id(category_id).id
        self._selected_cluster = None
        for cid, btn in self._cat_buttons.items():
            if cid == self._active_category:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._apply_filters()

    def _sync_quality_drawers(self) -> None:
        for drawer in (self._station_drawer, self._list_station_drawer):
            if drawer is not None:
                drawer.sync_quality_filters(
                    sort_by=self._sort_by,
                    hd_only=self._hd_only,
                    exact_geo_only=self._exact_geo_only,
                )

    def _reset_filters(self) -> None:
        self._active_category = "all"
        self._hd_only = False
        self._exact_geo_only = False
        self._selected_cluster = None
        self._remote_hits = []
        self._remote_searching = False
        self._sync_quality_drawers()
        if self._search_entry is not None and self._search_entry.get_text():
            self._search_entry.set_text("")
        else:
            self._search_query = ""
        for cid, btn in self._cat_buttons.items():
            if cid == "all":
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._apply_filters()

    def _on_sort_changed(self, sort_by: str) -> None:
        self._sort_by = sort_by
        self._sync_quality_drawers()
        self._apply_filters()

    def _on_hd_toggled(self, hd_only: bool) -> None:
        self._hd_only = bool(hd_only)
        self._selected_cluster = None
        self._sync_quality_drawers()
        self._apply_filters()

    def _on_exact_geo_toggled(self, exact_only: bool) -> None:
        self._exact_geo_only = bool(exact_only)
        self._selected_cluster = None
        self._sync_quality_drawers()
        self._apply_filters()

    def _current_map_center(self) -> tuple[float, float]:
        view = view_from_id(self._active_view_id)
        if view.is_globe and self._globe is not None:
            return (self._globe.camera.center_lat, self._globe.camera.center_lon)
        if self._osm_map is not None:
            return (self._osm_map.center_lat, self._osm_map.center_lon)
        return (view.center_lat, view.center_lon)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text().strip()
        self._selected_cluster = None
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = 0
        if len(self._search_query) < 3:
            self._remote_hits = []
            self._remote_searching = False
        elif self._widget_view:
            self._remote_searching = False
        else:
            self._remote_searching = True
            self._search_timer_id = GLib.timeout_add(450, self._trigger_remote_search)
        if len(self._search_query) >= 2 and not self._small_view and not self._widget_view and self._is_non_geo_view():
            self._select_view(self._last_map_view_id, animate=False)
        if (
            len(self._search_query) >= 2
            and not self._small_view
            and not self._widget_view
            and not self._is_map_hidden()
            and self._right_panel_mode != "stations"
        ):
            self._right_panel_mode = "stations"
            self.settings_store.set("drawer_open", True)
            self._apply_layout_mode()

        self._apply_filters()

    def _on_search_submit(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text().strip()
        if len(self._search_query) >= 2:
            self._remote_searching = True
            self._refresh_drawer()
            self._trigger_remote_search()

    def _trigger_remote_search(self) -> bool:
        self._search_timer_id = 0
        if self._widget_view:
            self._remote_searching = False
            self._refresh_drawer()
            return False
        q = self._search_query
        cat = self._active_category
        if len(q) < 2:
            self._remote_searching = False
            self._refresh_drawer()
            return False

        self._remote_searching = True
        self._refresh_drawer()

        def worker() -> None:
            hits: list[RadioStation] = []
            try:
                hits = self.catalog_client.search_remote(q, tag=cat if cat != "all" else None, limit=60)
            except Exception:  # noqa: BLE001 - never leave the spinner running
                hits = []
            finally:
                GLib.idle_add(self._on_remote_search_done, q, hits)

        threading.Thread(target=worker, name="remote-search", daemon=True).start()
        return False

    def _on_remote_search_done(self, query: str, hits: list[RadioStation]) -> bool:
        if query != self._search_query:
            return False
        self._remote_searching = False
        self._remote_hits = hits
        self._apply_filters()
        return False

    def _apply_filters(self) -> None:
        # Global search always searches across the whole world (per UX review)
        continent_filter: str | None = None
        if (
            not self._search_query
            and self._active_view_id in CONTINENT_IDS
            and self._continent_filter_only
        ):
            continent_filter = self._active_view_id

        pool = merge_stations(self._all_stations, self._remote_hits) if self._remote_hits else self._all_stations
        filtered = filter_stations(
            pool,
            category_id=self._active_category,
            query=self._search_query,
            continent_id=continent_filter,
            hd_only=self._hd_only,
            exact_geo_only=self._exact_geo_only,
        )
        c_lat, c_lon = self._current_map_center()
        self._filtered_stations = sort_stations(
            filtered,
            sort_by=self._sort_by,
            center_lat=c_lat,
            center_lon=c_lon,
        )

        geo_stations = [s for s in self._filtered_stations if s.has_geo]
        if self._globe is not None:
            self._globe.set_stations(geo_stations)
        if self._osm_map is not None:
            self._osm_map.set_stations(geo_stations)
        if self._hud_count_lbl is not None:
            suffix = " …" if self._catalog_loading else ""
            self._hud_count_lbl.set_text(_("{0} stations").format(len(geo_stations)) + suffix)
            self._update_skin_hud_mode()
        self._refresh_drawer()
        if self._widget_view:
            self._refresh_widget_view()

    def _on_cluster_selected(self, cluster: StationCluster) -> None:
        self._selected_cluster = cluster
        self._dismiss_preview_card()
        if not self._small_view and self._right_panel_mode != "stations":
            self._right_panel_mode = "stations"
            self.settings_store.set("drawer_open", True)
            self._apply_layout_mode()

        self._refresh_drawer()
        self._refresh_widget_view()

    def _clear_cluster_selection(self) -> None:
        self._selected_cluster = None
        if self._globe is not None:
            self._globe.set_selected_cluster(None)
        if self._osm_map is not None:
            self._osm_map.set_selected_cluster(None)
        self._refresh_drawer()

    def _active_filter_tags(self) -> list[str]:
        tags: list[str] = []
        if self._active_view_id in CONTINENT_IDS and self._continent_filter_only:
            tags.append(_(view_from_id(self._active_view_id).label_key))
        if self._active_category != "all":
            tags.append(_(category_from_id(self._active_category).label_key))
        if self._search_query:
            tags.append(f'"{self._search_query}"')
        if self._hd_only:
            tags.append("HD")
        if self._exact_geo_only:
            tags.append("GPS")
        return tags

    def _refresh_drawer(self) -> None:
        drawers = [d for d in (self._station_drawer, self._list_station_drawer) if d is not None]
        if not drawers:
            return
        fav_ids = {s.uuid for s in self.favorites_store.items}
        active_uuid = self._last_snapshot.station.uuid if self._last_snapshot.station else None

        if self._selected_cluster is not None:
            loc = self._selected_cluster.primary.location_label or self._selected_cluster.primary.country or _("Cluster")
            for drawer in drawers:
                drawer.set_stations(
                    loc,
                    list(self._selected_cluster.stations),
                    favorite_uuids=fav_ids,
                    active_uuid=active_uuid,
                    is_cluster=True,
                    searching=False,
                    has_filters=False,
                    active_filter_tags=[],
                )
            return

        if self._search_query:
            title = _("Search: {0}").format(self._search_query)
        elif self._active_view_id in CONTINENT_IDS and self._continent_filter_only:
            title = _(view_from_id(self._active_view_id).label_key)
        elif self._active_category != "all":
            title = _(category_from_id(self._active_category).label_key)
        else:
            title = _("Top Stations")

        tags = self._active_filter_tags()
        has_filters = bool(tags)
        for drawer in drawers:
            drawer.set_stations(
                title,
                self._filtered_stations,
                favorite_uuids=fav_ids,
                active_uuid=active_uuid,
                is_cluster=False,
                searching=self._remote_searching,
                has_filters=has_filters,
                active_filter_tags=tags,
            )

    # --- Playback, Sleep Timer, Scan Mode & Status ---

    def _mpris_play(self) -> None:
        if not self._last_snapshot.is_active:
            self._toggle_play_pause()

    def _set_sleep_timer(self, minutes: int) -> None:
        if minutes <= 0:
            self._cancel_sleep_timer(restore_volume=True)
            self._sched_autostop = False   # the user's own sleep timer replaces a schedule's "stop after"
            self._show_toast(_("Sleep timer off"))
            return
        self._set_sleep_timer_seconds(minutes * 60, announce=True)

    def _set_sleep_timer_seconds(self, seconds: int, *, announce: bool = False) -> None:
        self._cancel_sleep_timer(restore_volume=True)
        self._sched_autostop = False   # the user's own sleep timer replaces a schedule's "stop after"
        secs = max(1, int(seconds))
        self._sleep_remaining = secs
        if self._now_bar is not None:
            self._now_bar.set_sleep_remaining(self._sleep_remaining)
        self._sleep_timer_id = GLib.timeout_add_seconds(1, self._on_sleep_tick)
        if announce:
            self._show_toast(_("Sleep timer set for {0} min").format(max(1, (secs + 59) // 60)))

    def _cancel_sleep_timer(self, *, restore_volume: bool) -> None:
        if self._sleep_timer_id:
            GLib.source_remove(self._sleep_timer_id)
            self._sleep_timer_id = 0
        self._sleep_remaining = 0
        if restore_volume and self._sleep_pre_fade_vol is not None:
            vol = self._sleep_pre_fade_vol
            self._sleep_pre_fade_vol = None
            self.player.set_volume(vol)
        else:
            self._sleep_pre_fade_vol = None
        if self._now_bar is not None:
            self._now_bar.set_sleep_remaining(0)

    def _on_sleep_tick(self) -> bool:
        self._sleep_remaining -= 1
        if self._sleep_remaining <= 0:
            pre_vol = self._sleep_pre_fade_vol
            was_scheduled = self._sched_autostop
            self._sched_autostop = False
            self._sleep_timer_id = 0
            self._sleep_remaining = 0
            self._sleep_pre_fade_vol = None
            self._stop_playback()
            if pre_vol is not None:
                self.player.set_volume(pre_vol)
            if self._now_bar is not None:
                self._now_bar.set_sleep_remaining(0)
            if was_scheduled:
                self._show_toast(_("Scheduled stop"))
                if self._sched_cold and not self._window_ever_shown:
                    # started hidden by a schedule and never opened: nothing left to do
                    self._quit_when_idle(500)
            else:
                self._show_toast(_("Sleep timer finished"))
            return False
        if self._sleep_remaining <= 10:
            if self._sleep_pre_fade_vol is None:
                self._sleep_pre_fade_vol = self._last_snapshot.volume
            faded = max(0, int(round(self._sleep_pre_fade_vol * (self._sleep_remaining / 10.0))))
            self.player.set_volume(faded)
        if self._now_bar is not None:
            self._now_bar.set_sleep_remaining(self._sleep_remaining)
        self._refresh_widget_view()
        return True

    def _toggle_scan_mode(self) -> None:
        if self._scan_timer_id:
            self._stop_scan_mode()
            self._show_toast(_("Scan mode stopped"))
            return
        self._scan_remaining = 12
        self._step_station(1, skip_failed=True, live_only=True)
        if self._now_bar is not None:
            self._now_bar.set_scan_state(True, self._scan_remaining)
        self._scan_timer_id = GLib.timeout_add_seconds(1, self._on_scan_tick)
        self._show_toast(_("Scan mode started"))

    def _stop_scan_mode(self) -> None:
        if self._scan_timer_id:
            GLib.source_remove(self._scan_timer_id)
            self._scan_timer_id = 0
        self._scan_remaining = 0
        if self._now_bar is not None:
            self._now_bar.set_scan_state(False, 0)

    def _on_scan_tick(self) -> bool:
        self._scan_remaining -= 1
        if self._scan_remaining <= 0:
            self._scan_remaining = 12
            self._step_station(1, skip_failed=True, live_only=True)
        if self._now_bar is not None:
            self._now_bar.set_scan_state(True, self._scan_remaining)
        return True

    def _play_station(self, station: RadioStation, *, scheduled: bool = False) -> None:
        self._active_playlist_id = None
        self._active_playlist_entry_id = None
        self._cancel_quit_when_idle()
        if not scheduled:
            self._cancel_scheduled_play()   # a station the user picks ends a schedule's watch and auto-stop
        self.last_station_store.save(station)
        self.history_store.record(station)
        self._refresh_history_ui()
        self.player.play(station)
        if not station.is_on_demand:
            threading.Thread(
                target=self.catalog_client.report_click, args=(station.uuid,), daemon=True
            ).start()

    def _play_and_focus_station(self, station: RadioStation) -> None:
        self._play_station(station)
        if (
            self._page == "explore"
            and not self._small_view
            and not self._widget_view
            and not self._is_non_geo_view()
            and not self._is_map_hidden()
        ):
            self._focus_station(station)

    def _play_contribution(
        self,
        contribution: AudioContribution,
        *,
        start_at_sec: float = 0.0,
    ) -> None:
        self._stop_scan_mode()
        self._cancel_scheduled_play()
        active_c = self._last_snapshot.contribution
        if self._last_snapshot.is_on_demand and active_c is not None and active_c.id == contribution.id:
            if self._last_snapshot.is_active:
                self.player.pause()
                return
            if self._last_snapshot.status == "paused":
                self.player.resume()
                return
        if start_at_sec > 0:
            self.player.play_contribution(contribution, start_sec=float(start_at_sec))
        else:
            self.player.play_contribution(contribution)

    def _seek_to(self, seconds: float) -> None:
        self.player.seek(seconds)

    def _seek_relative(self, delta: float) -> None:
        self.player.seek_relative(delta)

    def _on_playback_eof_bg(self, finished: AudioContribution | None) -> None:
        GLib.idle_add(self._on_contribution_eof, finished)

    def _on_contribution_eof(self, finished: AudioContribution | None) -> bool:
        if finished is not None:
            self.podcast_store.mark_completed(finished, duration_sec=self._last_snapshot.duration_sec)
            self._last_saved_pod_key = ""
            self._last_saved_pod_sec = 0.0
            self._refresh_widget_view()
        if (
            finished is not None
            and self._last_snapshot.contribution is not None
            and self._last_snapshot.contribution.id == finished.id
            and self._last_snapshot.status == "stopped"
        ):
            if self._active_playlist_id and self._active_playlist_entry_id:
                pl = self.playlists_store.by_id(self._active_playlist_id)
                active_entry = (
                    next((e for e in pl.items if e.id == self._active_playlist_entry_id), None)
                    if pl is not None
                    else None
                )
                if active_entry is not None and active_entry.contribution is not None and (
                    active_entry.contribution.id == finished.id
                    or podcast_progress_key(active_entry.contribution) == podcast_progress_key(finished)
                ):
                    nxt_entry = self.playlists_store.next_after(self._active_playlist_id, self._active_playlist_entry_id)
                    if nxt_entry is not None:
                        self._play_playlist_entry(self._active_playlist_id, nxt_entry.id)
                        self._show_toast(_("Up next: {0}").format(nxt_entry.title[:48]))
                    else:
                        self._active_playlist_id = None
                        self._active_playlist_entry_id = None
                    return False
            nxt = self.topic_queue_store.next_after(finished.id)
            if nxt is not None:
                self._play_contribution(nxt)
                self._show_toast(_("Up next: {0}").format(nxt.title[:48]))
        return False

    def _cancel_topic_search(self) -> None:
        self._topic_search_gen += 1
        ev = getattr(self, "_planned_cancel_ev", None)
        if ev is not None:
            ev.set()

    def _on_topic_search(self, query: TopicSearchQuery, bypass_cache: bool) -> None:
        self._cancel_topic_search()
        gen = self._topic_search_gen
        if self._topic_view is not None:
            self._topic_view.set_loading(True)

        def worker() -> None:
            try:
                res = self.topic_aggregator.search(query, bypass_cache=bypass_cache)
            except Exception:
                res = TopicSearchResult(items=[], errors=[_("Topic search failed")])
            GLib.idle_add(self._on_topic_search_done, gen, query.query, res)

        threading.Thread(target=worker, name="topic-search", daemon=True).start()

    def _on_topic_search_done(self, gen: int, query_text: str, result: TopicSearchResult) -> bool:
        if gen != self._topic_search_gen:
            return False
        if self._topic_view is not None:
            self._topic_view.set_results(result, query_text)
        return False

    def _on_planned_topic_search(self, query: TopicSearchQuery) -> None:
        self._cancel_topic_search()
        gen = self._topic_search_gen
        cancel_ev = threading.Event()
        self._planned_cancel_ev = cancel_ev
        if self._topic_view is not None:
            self._topic_view.set_loading(True)

        svc = self.programme_service
        favs = list(self.favorites_store.items)
        subs = list(self.podcast_store.subscriptions)
        locale_cc = (os.environ.get("LC_ALL") or os.environ.get("LANG") or "").split(".")[0].split("_")[-1][:2].upper()
        countries = {locale_cc} if len(locale_cc) == 2 and locale_cc.isalpha() else set()
        for st in favs:
            if st.country_code:
                countries.add(st.country_code.upper())
        keys: list[str] = []
        seen_k: set[str] = set()
        for st in favs:
            src = svc.registry.match(st)
            k = src.key if src is not None else ""
            if k and k not in seen_k:
                seen_k.add(k)
                keys.append(k)
        for _name, k in svc.registry.known_names(countries or None):
            if k and k not in seen_k:
                seen_k.add(k)
                keys.append(k)

        def worker() -> None:
            try:
                res = search_planned_topics(
                    query.query,
                    programme_service=svc,
                    station_keys=keys,
                    podcast_client=self.podcast_client,
                    subscribed_shows=subs,
                    language=query.language,
                    broadcaster=query.broadcaster,
                    cancel=cancel_ev,
                )
            except Exception:
                res = PlannedTopicSearchResult(radio_hits=[], podcast_hits=[])
            GLib.idle_add(self._on_planned_topic_search_done, gen, query.query, res)

        threading.Thread(target=worker, name="planned-topic-search", daemon=True).start()

    def _on_planned_topic_search_done(
        self, gen: int, query_text: str, result: PlannedTopicSearchResult
    ) -> bool:
        if gen != self._topic_search_gen:
            return False
        if self._topic_view is not None:
            self._topic_view.set_planned_results(result, query_text)
        return False

    def _schedule_planned_radio_hit(self, hit: Any) -> None:
        st = None
        reg = self.programme_service.registry
        reg_st = reg.by_key(hit.station_key)
        stream_hosts = reg_st.stream_hosts if reg_st is not None else ()
        for cand in list(self.favorites_store.items) + list(self._all_stations):
            src = reg.match(cand)
            if src is not None and src.key == hit.station_key:
                if (
                    cand in self.favorites_store.items
                    or (stream_hosts and any(h in cand.stream_url.lower() for h in stream_hosts))
                ):
                    st = cand
                    break
        if st is None:
            self._show_toast(_("This station cannot be scheduled."))
            return
        dur_min = max(1, (hit.item.end_utc - hit.item.start_utc) // 60) if hit.item.end_utc > hit.item.start_utc else 60
        self._open_schedule_editor(
            st,
            start_at=hit.item.start_utc,
            duration_min=dur_min,
        )

    def _subscribe_planned_podcast(self, feed_url: str, show_title: str) -> None:
        if not feed_url:
            return
        show = PodcastShow(
            id=PodcastShow.id_for_feed(feed_url),
            title=show_title or "Podcast",
            feed_url=feed_url,
        )
        if self.podcast_store.is_subscribed(show.id):
            return
        if self.podcast_store.subscribe(show):
            self._show_toast(_("Subscribed to {0}").format(show.title[:40]))
        else:
            self._show_toast(_("Could not subscribe (limit reached)."))

    def _toggle_queue_item(self, item: AudioContribution) -> None:
        if self.topic_queue_store.contains(item.id):
            self.topic_queue_store.remove(item.id)
            self._show_toast(_("Removed from queue"))
        else:
            if self.topic_queue_store.add(item):
                self._show_toast(_("Saved to queue"))
        self._refresh_queue_ui()

    def _move_queue_item(self, from_idx: int, to_idx: int) -> None:
        self.topic_queue_store.move(from_idx, to_idx)
        self._refresh_queue_ui()

    def _queue_target(self, delta: int) -> AudioContribution | None:
        items = self.topic_queue_store.items
        if not items:
            return None
        active_cid = (
            self._last_snapshot.contribution.id
            if self._last_snapshot.contribution is not None
            else None
        )
        if active_cid is None:
            return items[0] if delta >= 0 else items[-1]
        if delta >= 0:
            return self.topic_queue_store.next_after(active_cid)
        return self.topic_queue_store.previous_before(active_cid)

    def _step_queue(self, delta: int) -> None:
        target = self._queue_target(delta)
        if target is not None:
            self._play_contribution(target)

    def _remove_from_queue(self, item_id: str) -> None:
        if self.topic_queue_store.remove(item_id) is not None:
            self._refresh_queue_ui()

    def _clear_queue(self) -> None:
        snapshot = self.topic_queue_store.clear_with_snapshot()
        if not snapshot:
            return
        self._queue_undo_snapshot = snapshot
        if self._queue_undo_lbl is not None:
            self._queue_undo_lbl.set_text(_("Cleared {0} items from Up Next").format(len(snapshot)))
        if self._queue_undo_bar is not None:
            self._queue_undo_bar.set_visible(True)
        if self._queue_undo_timer_id:
            GLib.source_remove(self._queue_undo_timer_id)
        self._queue_undo_timer_id = GLib.timeout_add(7000, self._dismiss_queue_undo)
        self._refresh_queue_ui()

    def _undo_clear_queue(self) -> None:
        snapshot = self._queue_undo_snapshot
        self._dismiss_queue_undo()
        if snapshot:
            self.topic_queue_store.restore_all(snapshot)
            self._refresh_queue_ui()

    def _dismiss_queue_undo(self) -> bool:
        if self._queue_undo_timer_id:
            GLib.source_remove(self._queue_undo_timer_id)
            self._queue_undo_timer_id = 0
        self._queue_undo_snapshot = []
        if self._queue_undo_bar is not None:
            self._queue_undo_bar.set_visible(False)
        return False

    def _refresh_queue_ui(self) -> None:
        items = self.topic_queue_store.items
        active_cid = (
            self._last_snapshot.contribution.id
            if self._last_snapshot.contribution is not None
            else None
        )
        if self._favorites_panel is not None:
            self._favorites_panel.set_queue(items, active_cid)
        if self._up_next_panel is not None:
            self._up_next_panel.set_items(
                items,
                active_id=active_cid,
                is_playing=self._last_snapshot.status == "playing",
            )
        if self._topic_view is not None:
            self._topic_view.set_queue_ids({c.id for c in items})
        can_prev = self._queue_target(-1) is not None
        can_next = self._queue_target(1) is not None
        if self._now_bar is not None:
            self._now_bar.set_queue_count(len(items))
            self._now_bar.set_episode_nav(can_prev=can_prev, can_next=can_next)
        if self.mpris is not None:
            self.mpris.set_queue_nav(can_prev=can_prev, can_next=can_next)

    def _open_safe_https_url(self, url: str) -> None:
        clean = (url or "").strip()
        if not is_safe_https_url(clean):
            return
        try:
            Gio.AppInfo.launch_default_for_uri_async(clean, None, None, None, None)
        except Exception:
            pass

    def _retry_active_station(self) -> None:
        if self._last_snapshot.contribution is not None:
            self._play_contribution(self._last_snapshot.contribution)
            return
        st = self._last_snapshot.station
        if st is not None:
            self._failed_uuids.discard(st.uuid)
            self._play_station(st)

    def _step_station(self, delta: int, *, skip_failed: bool = False, live_only: bool = False) -> None:
        """Surf to Previous (-1) or Next (+1) station, or step within Up Next when on-demand."""
        if self._last_snapshot.is_on_demand and not live_only:
            self._step_queue(delta)
            return

        active = self._last_snapshot.station
        favs = self.favorites_store.items
        if self._selected_cluster is not None and len(self._selected_cluster.stations) > 1:
            pool = list(self._selected_cluster.stations)
        elif active is not None and any(f.uuid == active.uuid for f in favs) and len(favs) > 1:
            pool = favs
        else:
            pool = list(self._filtered_stations) or list(self._all_stations)
        if not pool:
            return
        if active is None:
            choice = pool[0]
        else:
            idx = next((i for i, s in enumerate(pool) if s.uuid == active.uuid), -1)
            choice = pool[0] if idx < 0 else pool[(idx + delta) % len(pool)]
            if skip_failed and len(pool) > 1:
                for step in range(1, len(pool) + 1):
                    cand = pool[(max(idx, 0) + delta * step) % len(pool)]
                    if cand.uuid not in self._failed_uuids:
                        choice = cand
                        break
        self._play_and_focus_station(choice)

    def _widget_toggle_play_pause(self) -> None:
        snap = self._last_snapshot
        if snap.is_active or snap.status in ("connecting", "buffering"):
            self._stop_scan_mode()
            self._cancel_scheduled_play()
            self.player.pause()
        elif snap.is_on_demand and snap.contribution is not None:
            self.player.resume()
        elif snap.station is not None:
            self._play_station(snap.station)
        elif self.favorites_store.items:
            self._play_station(self.favorites_store.items[0])
        elif self.podcast_store.favorites:
            self._play_podcast_show(self.podcast_store.favorites[0])
        elif self.streaming_favorites_store.items:
            self._play_streaming_item(self.streaming_favorites_store.items[0])
        else:
            res = self.podcast_store.resumable_entries(1)
            if res:
                ep = res[0].to_contribution()
                if ep is not None:
                    self._play_contribution(ep)
                    return
            self._toggle_play_pause()

    def _toggle_queue_item(self, contribution: AudioContribution) -> None:
        if any(q.id == contribution.id for q in self.topic_queue_store.items):
            self._remove_from_queue(contribution.id)
        else:
            self.topic_queue_store.add(contribution)
            self._refresh_queue_ui()
        self._refresh_widget_view()

    def _toggle_favorite_podcast(self, show: PodcastShow) -> None:
        self.podcast_store.toggle_favorite(show)
        self._refresh_widget_view()

    def _clear_podcast_feed_error(self) -> None:
        self._podcast_feed_error = None
        self._refresh_widget_view()

    def _open_podcast_show(self, show: PodcastShow) -> None:
        self._podcast_feed_gen += 1
        gen = self._podcast_feed_gen
        self._loading_podcast_id = None
        self._selected_podcast = show
        self._podcast_feed_loading = True
        self._podcast_feed_error = None
        self._refresh_widget_view()

        def worker() -> None:
            res = None
            err: str | None = None
            try:
                res = self.podcast_client.load_feed(show.feed_url, fallback_show=show)
            except Exception:
                err = _("Could not load this podcast feed.")
            GLib.idle_add(self._on_podcast_feed_loaded, gen, show, res, err, False)

        threading.Thread(target=worker, name="podcast-feed", daemon=True).start()

    def _play_podcast_show(self, show: PodcastShow) -> None:
        self._podcast_feed_gen += 1
        gen = self._podcast_feed_gen
        self._loading_podcast_id = show.id
        self._podcast_feed_loading = False
        self._podcast_feed_error = None
        self._refresh_widget_view()

        def worker() -> None:
            res = None
            err: str | None = None
            try:
                res = self.podcast_client.load_feed(show.feed_url, fallback_show=show)
            except Exception:
                err = _("Could not load this podcast feed.")
            GLib.idle_add(self._on_podcast_feed_loaded, gen, show, res, err, True)

        threading.Thread(target=worker, name="podcast-play", daemon=True).start()

    def _on_podcast_feed_loaded(self, gen: int, show: PodcastShow, res, err: str | None, auto_play: bool) -> bool:
        if gen != self._podcast_feed_gen:
            return False
        if self._loading_podcast_id == show.id:
            self._loading_podcast_id = None
        self._podcast_feed_loading = False
        if err is not None:
            self._podcast_feed_error = err
            self._refresh_widget_view()
            return False
        if res is None or not res.episodes:
            self._podcast_feed_error = _("No episodes found in this feed.")
            self._refresh_widget_view()
            return False
        self._selected_podcast = res.show
        self._selected_episodes = list(res.episodes)
        if auto_play:
            target = res.episodes[0]
            for ep in res.episodes:
                prog = self.podcast_store.progress_for(ep)
                if prog is not None and prog.can_resume:
                    target = ep
                    break
            self._play_contribution(target)
        self._refresh_widget_view()
        return False

    def _widget_dir_stations(self) -> list[RadioStation]:
        if not self._widget_search_query:
            return list(self._all_stations)
        pool = (
            merge_stations(self._all_stations, self._widget_remote_hits)
            if self._widget_remote_hits
            else self._all_stations
        )
        filtered = filter_stations(
            pool,
            category_id="all",
            query=self._widget_search_query,
            continent_id=None,
            hd_only=False,
            exact_geo_only=False,
        )
        c_lat, c_lon = self._current_map_center()
        return sort_stations(
            filtered,
            sort_by=self._sort_by,
            center_lat=c_lat,
            center_lon=c_lon,
        )

    def _on_widget_search_changed(self, text: str) -> None:
        q = text.strip()
        if q != self._widget_search_query:
            self._widget_remote_search_gen += 1
            self._widget_remote_searching = False
            self._widget_remote_hits = []
            self._podcast_search_gen += 1
            self._podcast_searching = False
            self._podcast_results = []
        self._widget_search_query = q
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = 0
        self._refresh_widget_view()

    def _on_widget_search_submitted(self, text: str) -> None:
        q = text.strip()
        if not q:
            return
        if parse_apple_podcast_url(q) is not None:
            self._resolve_and_open_apple_podcast_url(q)
            return
        self._widget_search_query = q
        self._widget_remote_search_gen += 1
        rgen = self._widget_remote_search_gen
        self._podcast_search_gen += 1
        pgen = self._podcast_search_gen
        if len(q) >= 2:
            self._widget_remote_searching = True

            def radio_worker() -> None:
                hits: list[RadioStation] = []
                try:
                    hits = self.catalog_client.search_remote(q, tag=None, limit=60)
                except Exception:  # noqa: BLE001 - never leave the spinner running
                    hits = []
                finally:
                    GLib.idle_add(self._on_widget_remote_search_done, rgen, q, hits)

            threading.Thread(target=radio_worker, name="widget-remote-search", daemon=True).start()
        else:
            self._widget_remote_searching = False
            self._widget_remote_hits = []
        self._podcast_searching = True
        self._refresh_widget_view()

        def worker() -> None:
            shows: list[PodcastShow] = []
            try:
                shows = self.podcast_client.search_shows(q, language=current_language())
            except Exception:
                shows = []
            GLib.idle_add(self._on_podcast_search_done, pgen, q, shows)

        threading.Thread(target=worker, name="podcast-search", daemon=True).start()

    def _on_widget_remote_search_done(self, gen: int, query: str, hits: list[RadioStation]) -> bool:
        if gen != self._widget_remote_search_gen or query != self._widget_search_query:
            if gen == self._widget_remote_search_gen:
                self._widget_remote_searching = False
                self._refresh_widget_view()
            return False
        self._widget_remote_searching = False
        self._widget_remote_hits = hits
        self._refresh_widget_view()
        return False

    def _on_podcast_search_done(self, gen: int, query: str, shows: list[PodcastShow]) -> bool:
        if gen != self._podcast_search_gen or query != self._widget_search_query:
            if gen == self._podcast_search_gen:
                self._podcast_searching = False
                self._refresh_widget_view()
            return False
        self._podcast_searching = False
        self._podcast_results = shows
        self._refresh_widget_view()
        return False

    def _set_schedule_enabled(self, entry_id: str, enabled: bool) -> None:
        try:
            self.schedule_store.set_enabled(entry_id, enabled)
        except ScheduleError:
            self._show_toast(_("This time has passed. Edit it to pick a new time."))
            self._refresh_schedule_ui()
            return
        except (TimeoutError, OSError):
            self._show_toast(_("Could not save the schedule. Please try again."))
            return
        self._refresh_schedule_ui()

    def _refresh_widget_view(self) -> None:
        if self._widget_view_ctrl is None or not self._widget_view:
            return
        doc = self.schedule_store.load()
        self._widget_view_ctrl.set_state(
            snapshot=self._last_snapshot,
            fav_stations=self.favorites_store.items,
            dir_stations=self._widget_dir_stations(),
            podcast_store=self.podcast_store,
            podcast_results=self._podcast_results,
            selected_podcast=self._selected_podcast,
            selected_episodes=self._selected_episodes,
            loading_podcast_id=self._loading_podcast_id,
            podcast_feed_loading=self._podcast_feed_loading,
            podcast_feed_error=self._podcast_feed_error,
            searching=self._widget_remote_searching or self._podcast_searching,
            schedule_book=doc,
            schedule_timer_failed=self._timer_failed,
            sleep_seconds_left=self._sleep_remaining,
            streaming_now=self._streaming_now,
            streaming_favorites=self.streaming_favorites_store.items,
        )

    def _can_relaunch_view_mode(self) -> bool:
        return bool(self.get_is_registered()) and Path(sys.argv[0]).name == "earth_radio_app.py"

    def _save_relaunch_state(self) -> None:
        """Persist one-shot playback & timer state across Full <-> Widget execv()."""
        from radio.paths import atomic_write_json, config_dir
        snap = self._last_snapshot
        payload: dict[str, Any] = {}
        if snap.is_on_demand and snap.contribution is not None and snap.is_active:
            payload["contribution"] = snap.contribution.to_dict()
            payload["position_sec"] = float(snap.position_sec or 0.0)
        if self._sleep_remaining > 0:
            payload["sleep_end_epoch"] = int(time.time()) + int(self._sleep_remaining)
            payload["sched_autostop"] = bool(self._sched_autostop)
        if self._streaming_stop_end_epoch > int(time.time()):
            payload["streaming_stop_end_epoch"] = int(self._streaming_stop_end_epoch)
        if self._overlay_anchor is not None:
            payload["overlay_anchor"] = [self._overlay_anchor[0], int(self._overlay_anchor[1])]
        if self._overlay_monitor_name:
            payload["overlay_monitor"] = self._overlay_monitor_name
        if payload:
            try:
                atomic_write_json(config_dir() / "relaunch_state.json", payload, mode=0o600)
            except OSError:
                pass

    def _consume_relaunch_state(self) -> None:
        """Restore and delete one-shot relaunch_state.json after startup."""
        from radio.paths import config_dir, read_json_file
        from radio.topic_search import AudioContribution
        p = config_dir() / "relaunch_state.json"
        if not p.exists():
            return
        data = read_json_file(p)
        try:
            p.unlink()
        except OSError:
            pass
        if not isinstance(data, dict):
            return
        contrib_raw = data.get("contribution")
        if isinstance(contrib_raw, dict):
            try:
                contrib = AudioContribution.from_dict(contrib_raw)
                pos = float(data.get("position_sec") or 0.0)
                if contrib is not None:
                    self._play_contribution(contrib, start_at_sec=max(0.0, pos))
            except Exception:
                pass
        end_epoch = int(data.get("sleep_end_epoch") or 0)
        remaining = end_epoch - int(time.time())
        if remaining > 0:
            if data.get("sched_autostop"):
                self._arm_scheduled_stop(remaining)
            else:
                self._set_sleep_timer_seconds(remaining, announce=False)
        stream_end = int(data.get("streaming_stop_end_epoch") or 0)
        rem_stream = stream_end - int(time.time())
        if rem_stream > 0 and self.spotify_client.is_connected():
            self._arm_streaming_stop(rem_stream)
        raw_anchor = data.get("overlay_anchor")
        if self._overlay_anchor is None and isinstance(raw_anchor, list) and len(raw_anchor) == 2:
            parsed = parse_anchor_arg(f"{raw_anchor[0]}:{raw_anchor[1]}")
            if parsed is not None:
                self._overlay_anchor = parsed
        raw_mon = data.get("overlay_monitor")
        if self._overlay_monitor_name is None and isinstance(raw_mon, str) and raw_mon.strip():
            self._overlay_monitor_name = raw_mon.strip()[:64]
        if self._overlay_mode and (self._overlay_anchor is not None or self._overlay_monitor_name is not None):
            self._apply_overlay_monitor()
            self._position_overlay_card()

    def _relaunch_for_view_mode(self, mode: str, extra_args: list[str] | None = None) -> None:
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        self._save_window_geometry()
        if self._cols_save_id:
            GLib.source_remove(self._cols_save_id)
            self._save_column_widths()
        snap = self._last_snapshot
        if snap.is_on_demand and snap.contribution is not None:
            self.podcast_store.record_progress(
                snap.contribution,
                snap.position_sec,
                duration_sec=snap.duration_sec,
            )
        was_active = snap.is_active
        was_station = snap.station
        if was_station is not None and not snap.is_on_demand:
            self.last_station_store.save(was_station)
        self._save_relaunch_state()
        self._shutdown_ask_ai()
        if self.mpris is not None:
            self.mpris.dispose()
        self.player.dispose()
        self.tile_fetcher.shutdown()
        flag = "--widget" if mode in ("widget", "small") else "--full"
        argv = [sys.executable, sys.argv[0], flag]
        if extra_args:
            argv.extend(extra_args)
        if was_active and was_station is not None and not snap.is_on_demand:
            argv.append("--resume")
        os.execv(sys.executable, argv)

    def _apply_view_mode(self, mode: str) -> None:
        norm = (mode or "full").strip().lower()
        want_floating = norm in ("widget", "small")
        if want_floating != (self._app_id == WIDGET_APP_ID) and self._can_relaunch_view_mode():
            self._relaunch_for_view_mode("widget" if want_floating else "full")
            return
        self._return_to_widget_after_overlay = False
        self._page = "explore"
        self._settings_open = False
        if want_floating:
            self._widget_view = True
            self._small_view = False
            if self._window is not None:
                ws = self.settings_store.get("widget_size", [380, 520])
                if isinstance(ws, list) and len(ws) == 2:
                    if self._overlay_mode:
                        self._apply_overlay_card_size(max(300, int(ws[0])), max(110, int(ws[1])))
                    else:
                        self._window.set_default_size(max(300, int(ws[0])), max(110, int(ws[1])))
        else:
            self._widget_view = False
            self._small_view = False
        self._apply_layout_mode()
        self._sync_effective_theme()

    def _sync_effective_theme(self) -> None:
        is_player = bool((self._widget_view or self._small_view) and not self._settings_open and self._page == "explore")
        wskin = str(self.settings_store.get("widget_skin", "follow"))
        askin = str(self.settings_store.get("app_skin", "native"))
        eff_skin = wskin if (is_player and wskin != "follow") else askin
        wcor = str(self.settings_store.get("widget_corners", "follow"))
        acor = str(self.settings_store.get("corners", "windows"))
        eff_cor = wcor if (is_player and wcor != "follow") else acor
        self.theme.app_skin = eff_skin if eff_skin in APP_SKINS else "native"
        self.theme.corners_mode = eff_cor
        self.theme.apply(force=True)


    def _toggle_widget_view(self) -> None:
        self._apply_view_mode("full" if self._widget_view else "widget")

    def _toggle_play_pause(self) -> None:
        if self._last_snapshot.is_active:
            self._stop_scan_mode()
            self._cancel_scheduled_play()
            self.player.pause()
        elif self._last_snapshot.is_on_demand:
            self.player.resume()
        elif self._last_snapshot.station is not None:
            self._play_station(self._last_snapshot.station)
        elif self._filtered_stations:
            self._play_and_focus_station(self._filtered_stations[0])
        elif self._all_stations:
            self._play_and_focus_station(self._all_stations[0])
        else:
            self.player.toggle_play_pause()

    def _stop_playback(self) -> None:
        self._stop_scan_mode()
        self._cancel_scheduled_play()
        self.player.stop()

    def _surprise_me(self) -> None:
        base_pool = [s for s in self._filtered_stations if s.has_geo] or self._all_stations
        if not base_pool:
            return
        active_uuid = self._last_snapshot.station.uuid if self._last_snapshot.station else None
        candidates = [
            s for s in base_pool if s.uuid != active_uuid and s.uuid not in self._failed_uuids
        ]
        if not candidates:
            candidates = [s for s in base_pool if s.uuid != active_uuid] or base_pool
        choice = random.choice(candidates)
        self._play_and_focus_station(choice)

    def _focus_station(self, station: RadioStation) -> None:
        if not station.has_geo or station.lat is None or station.lon is None:
            return
        layout_changed = False
        if self._settings_open:
            self._page = "explore"
            self._settings_open = False
            layout_changed = True
        if self._small_view or self._widget_view:
            if self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                self._relaunch_for_view_mode("full")
                return
            self._small_view = False
            self._widget_view = False
            layout_changed = True
        if self._is_map_hidden():
            self.settings_store.set("hide_map", False)
            layout_changed = True
        if self._is_non_geo_view():
            self._select_view(self._last_map_view_id or "atlas", animate=False)
        elif layout_changed:
            self._apply_layout_mode()

        view = view_from_id(self._active_view_id)
        if view.is_globe and self._globe is not None:
            self._globe.fly_to(station.lat, station.lon, zoom=max(self._globe.camera.zoom, 2.4))
        elif self._osm_map is not None:
            # If currently filtering another continent, switch smoothly to station's continent
            if (
                self._active_view_id in CONTINENT_IDS
                and self._continent_filter_only
                and station.continent in CONTINENT_IDS
                and station.continent != self._active_view_id
            ):
                self._select_view(station.continent, animate=False)
            self._osm_map.fly_to(station.lat, station.lon, zoom=max(self._osm_map.zoom, 7.0), duration=0.55)

    def _focus_active_station(self) -> None:
        if self._last_snapshot.station is not None:
            if self._small_view:
                if self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                    self._relaunch_for_view_mode("full")
                    return
                self._small_view = False
            if self._is_map_hidden():
                self.settings_store.set("hide_map", False)
            self._apply_layout_mode()

            self._focus_station(self._last_snapshot.station)

    def _open_station_website(self, station: RadioStation) -> None:
        url = (station.homepage or "").strip()
        if not is_safe_stream_url(url):
            return
        try:
            Gio.AppInfo.launch_default_for_uri_async(url, None, None, None, None)
        except Exception:
            pass

    def _on_volume_changed(self, vol: int) -> None:
        self.player.set_volume(vol)
        if self._vol_save_timer_id:
            GLib.source_remove(self._vol_save_timer_id)
        self._vol_save_timer_id = GLib.timeout_add(300, self._save_volume_debounced, vol)

    def _save_volume_debounced(self, vol: int) -> bool:
        self._vol_save_timer_id = 0
        self.settings_store.set("volume", vol)
        self._publish_status()
        return False

    def _toggle_mute(self) -> None:
        new_muted = not self._last_snapshot.muted
        self.player.set_muted(new_muted)
        self.settings_store.set("muted", new_muted)

    def _on_playback_change_bg(self, snap: PlaybackSnapshot) -> None:
        GLib.idle_add(self._apply_playback_snapshot, snap)

    def _apply_playback_snapshot(self, snap: PlaybackSnapshot) -> bool:
        prev = self._last_snapshot
        self._last_snapshot = snap
        active_st = snap.station
        active_cid = snap.contribution.id if snap.contribution is not None else None
        if active_st is not None and not snap.is_on_demand:
            if snap.status == "error":
                if len(self._failed_uuids) >= 5000:
                    self._failed_uuids.clear()
                self._failed_uuids.add(active_st.uuid)
                if self._scan_timer_id:
                    # Skip dead stations quickly in Scan mode
                    self._scan_remaining = 1
            elif snap.status == "playing":
                self._failed_uuids.discard(active_st.uuid)
                if snap.stream_title:
                    if self.history_store.update_track(active_st.uuid, snap.stream_title):
                        self._refresh_history_ui()
                    if self.song_log_store.record(active_st, snap.stream_title):
                        self._refresh_songs_ui()
        can_prev = self._queue_target(-1) is not None
        can_next = self._queue_target(1) is not None
        if self.mpris is not None:
            self.mpris.set_queue_nav(can_prev=can_prev, can_next=can_next)
            self.mpris.update(snap)

        is_fav = bool(active_st and not snap.is_on_demand and self.favorites_store.is_favorite(active_st.uuid))
        if self._now_bar is not None:
            self._now_bar.update(snap, is_favorite=is_fav)
            self._now_bar.set_episode_nav(can_prev=can_prev, can_next=can_next)
        map_st = None if snap.is_on_demand else active_st
        if self._globe is not None:
            self._globe.set_playback(map_st, snap.status == "playing" and map_st is not None)
        if self._osm_map is not None:
            self._osm_map.set_playback(map_st, snap.status == "playing" and map_st is not None)
        if self._favorites_panel is not None:
            self._favorites_panel.set_active_uuid(
                active_st.uuid if map_st else None,
                active_contribution_id=active_cid,
            )
        if self._up_next_panel is not None:
            self._up_next_panel.set_items(
                self.topic_queue_store.items,
                active_id=active_cid,
                is_playing=snap.status == "playing",
            )
        if self._topic_view is not None:
            self._topic_view.set_active_contribution(active_cid, is_playing=snap.status == "playing")
        fav_ids = {s.uuid for s in self.favorites_store.items}
        if self._station_drawer is not None:
            self._station_drawer.update_state(
                favorite_uuids=fav_ids,
                active_uuid=active_st.uuid if map_st else None,
            )
        if self._list_station_drawer is not None:
            self._list_station_drawer.update_state(
                favorite_uuids=fav_ids,
                active_uuid=active_st.uuid if map_st else None,
            )
        self._update_preview_card_fav()
        # Skip immediate disk write when only volume or on-demand playback position moved
        same_core = (
            prev.status == snap.status
            and prev.station == snap.station
            and prev.contribution == snap.contribution
            and prev.stream_title == snap.stream_title
            and prev.live_codec == snap.live_codec
            and prev.live_bitrate == snap.live_bitrate
            and prev.error_message == snap.error_message
            and prev.is_on_demand == snap.is_on_demand
            and prev.muted == snap.muted
        )
        if snap.is_on_demand and snap.contribution is not None and snap.status in ("playing", "paused"):
            pos = float(getattr(snap, "position_sec", 0.0) or 0.0)
            dur = float(getattr(snap, "duration_sec", 0.0) or 0.0)
            if pos >= 5.0:
                pkey = podcast_progress_key(snap.contribution)
                entering_pause = snap.status == "paused" and self._last_saved_pod_status != "paused"
                if (
                    pkey != self._last_saved_pod_key
                    or abs(pos - self._last_saved_pod_sec) >= 5.0
                    or entering_pause
                ):
                    self.podcast_store.record_progress(snap.contribution, pos, duration_sec=dur)
                    self._last_saved_pod_key = pkey
                    self._last_saved_pod_sec = pos
                    self._last_saved_pod_status = snap.status
        else:
            self._last_saved_pod_status = snap.status
        if not same_core:
            self._publish_status()
            self._sync_ai_context()
        self._refresh_widget_view()
        self._watch_scheduled_snapshot(snap)
        return False

    def _publish_status(self) -> None:
        snap = self._last_snapshot
        st = snap.station
        station_name = st.display_name if st else ""
        title = snap.stream_title or (st.location_label if st else "")
        pidfile.write_status(
            {
                "running": True,
                "status": snap.status,
                "playing": snap.status == "playing",
                "connecting": snap.status in ("connecting", "buffering"),
                "error": snap.status == "error",
                "muted": snap.muted,
                "station": station_name[:120],
                "title": title[:160],
                "pid": os.getpid(),
                "starttime": self._starttime,
            }
        )

    # --- Favorites & History actions ---

    def _refresh_history_ui(self) -> None:
        if self._favorites_panel is not None:
            active_uuid = self._last_snapshot.station.uuid if self._last_snapshot.station else None
            self._favorites_panel.set_history(self.history_store.items, active_uuid)

    def _clear_history(self) -> None:
        self.history_store.clear()
        self._refresh_history_ui()

    def _refresh_songs_ui(self) -> None:
        if self._favorites_panel is not None:
            self._favorites_panel.set_songs(self.song_log_store.items)

    def _clear_songs(self) -> None:
        self.song_log_store.clear()
        self._refresh_songs_ui()

    def _copy_song_title(self, title: str) -> None:
        self._copy_to_clipboard(title, _("Copied: {0}").format(title[:48]))

    def _lookup_song(self, provider: str, title: str) -> None:
        url = lookup_song_url(provider, title)
        if not url:
            return
        try:
            Gio.AppInfo.launch_default_for_uri_async(url, None, None, None, None)
        except Exception:
            pass

    def _music_export_dir(self) -> Path:
        target = Path.home() / "Music"
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            return Path.home()

    def _export_songs_csv(self) -> None:
        entries = self.song_log_store.items
        if not entries:
            return
        out = self._music_export_dir() / "Earth Radio Map Songs.csv"
        try:
            export_songs_csv(out, entries)
            self._show_toast(_("Saved {0}").format(out.name))
        except OSError:
            pass

    def _export_favorites_m3u(self) -> None:
        items = self.favorites_store.items
        if not items:
            self._show_toast(_("No favorites to export"))
            return
        out = self._music_export_dir() / "Earth Radio Map Favorites.m3u"
        try:
            export_m3u_file(out, items)
            self._show_toast(_("Saved {0}").format(out.name))
        except OSError:
            pass

    def _export_favorites_json(self) -> None:
        items = self.favorites_store.items
        if not items:
            self._show_toast(_("No favorites to export"))
            return
        out = self._music_export_dir() / "Earth Radio Map Favorites.json"
        try:
            export_json_file(out, items)
            self._show_toast(_("Saved {0}").format(out.name))
        except OSError:
            pass

    def _import_playlist_dialog(self) -> None:
        if self._window is None:
            return
        yielded = self._begin_overlay_dialog_yield()
        try:
            dialog = Gtk.FileDialog()
            dialog.set_title(_("Import playlist (M3U/PLS/JSON)"))
            flt = Gtk.FileFilter()
            flt.set_name(_("Radio playlists (*.m3u, *.pls, *.json)"))
            for pat in ("*.m3u", "*.m3u8", "*.pls", "*.json"):
                flt.add_pattern(pat)
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(flt)
            dialog.set_filters(filters)
            dialog.open(
                None if self._overlay_mode else self._window,
                None,
                lambda d, r, y=yielded: self._on_import_playlist_done(d, r, yielded=y),
            )
        except Exception:
            if yielded:
                self._end_overlay_dialog_yield()

    def _on_import_playlist_done(self, dialog: Gtk.FileDialog, result, *, yielded: bool = False) -> None:
        try:
            try:
                gfile = dialog.open_finish(result)
            except Exception:
                return
            if gfile is None:
                return
            path_str = gfile.get_path()
            if not path_str:
                return
            try:
                imported = import_playlist_file(Path(path_str))
            except Exception:  # noqa: BLE001 - a crafted playlist must never break the window
                imported = []
            added = self.favorites_store.import_stations(imported)
            self._refresh_favorites_ui()
            if added > 0:
                self._show_toast(_("Imported {0} stations").format(added))
            else:
                self._show_toast(_("No new valid stations found"))
        finally:
            if yielded:
                self._end_overlay_dialog_yield()

    def _sync_from_maprisma(self) -> None:
        try:
            imported = load_maprisma_radio_favorites()
        except Exception:  # noqa: BLE001
            imported = []
        added = self.favorites_store.import_stations(imported)
        self._refresh_favorites_ui()
        if added > 0:
            self._show_toast(_("Imported {0} stations from Maprisma Radio").format(added))
        else:
            self._show_toast(_("No new stations found in Maprisma Radio"))

    def _open_custom_station_dialog(self) -> None:
        if self._window is None:
            return
        dlg = Gtk.Window(transient_for=None if self._overlay_mode else self._window, modal=True, title=_("Add custom stream"))
        dlg.add_css_class("erm-window")
        dlg.set_default_size(420, -1)
        dlg.set_resizable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)

        hdr = Gtk.Label(label=_("Add custom stream"))
        hdr.add_css_class("erm-title")
        hdr.set_xalign(0.0)
        box.append(hdr)

        def make_field(placeholder: str, max_len: int) -> Gtk.Entry:
            e = Gtk.Entry()
            e.add_css_class("erm-search")
            e.set_placeholder_text(placeholder)
            guard_text_field(e, max_length=max_len)
            box.append(e)
            return e

        name_e = make_field(_("Station name *"), 140)
        url_e = make_field(_("Stream URL (https://…) *"), 512)
        home_e = make_field(_("Website URL (optional)"), 256)
        country_e = make_field(_("Country or city (optional)"), 80)
        group_e = make_field(_("Group (optional, e.g. Focus)"), 48)

        err_lbl = Gtk.Label(label="")
        err_lbl.add_css_class("erm-err-text")
        err_lbl.set_xalign(0.0)
        err_lbl.set_visible(False)
        box.append(err_lbl)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.add_css_class("erm-btn")
        cancel_btn.connect("clicked", lambda _b: dlg.close())
        add_btn = Gtk.Button(label=_("Add & Play"))
        add_btn.add_css_class("erm-btn")
        add_btn.add_css_class("accent")

        def submit(*_args) -> None:
            st = create_custom_station(
                name=name_e.get_text(),
                stream_url=url_e.get_text(),
                homepage=home_e.get_text(),
                country=country_e.get_text(),
                group=group_e.get_text(),
            )
            if st is None:
                err_lbl.set_text(_("Please enter a valid public http:// or https:// stream URL."))
                err_lbl.set_visible(True)
                return
            self.favorites_store.add(st)
            self._refresh_favorites_ui()
            dlg.close()
            self._play_and_focus_station(st)
            self._show_toast(_("Added {0}").format(st.display_name))

        url_e.connect("activate", submit)
        add_btn.connect("clicked", submit)
        btn_row.append(cancel_btn)
        btn_row.append(add_btn)
        box.append(btn_row)
        dlg.set_child(box)
        self._yield_overlay_for_dialog(dlg)
        dlg.present()

    def _set_favorite_group(self, uuid: str, group: str) -> None:
        self.favorites_store.set_group(uuid, group)
        self._refresh_favorites_ui()

    def _refresh_favorites_ui(self) -> None:
        items = self.favorites_store.items
        active_st = self._last_snapshot.station
        active_uuid = active_st.uuid if active_st else None
        if self._favorites_panel is not None:
            self._favorites_panel.set_favorites(items, active_uuid)
        fav_ids = {s.uuid for s in items}
        if self._station_drawer is not None:
            self._station_drawer.update_state(
                favorite_uuids=fav_ids,
                active_uuid=active_uuid,
            )
        if self._list_station_drawer is not None:
            self._list_station_drawer.update_state(
                favorite_uuids=fav_ids,
                active_uuid=active_uuid,
            )
        self._update_preview_card_fav()
        if self._now_bar is not None:
            self._now_bar.update(
                self._last_snapshot,
                is_favorite=bool(active_st and self.favorites_store.is_favorite(active_st.uuid)),
            )
        self._refresh_widget_view()

    def _toggle_favorite(self, station: RadioStation) -> None:
        if self.favorites_store.is_favorite(station.uuid):
            self._remove_favorite(station.uuid)
        else:
            self.favorites_store.add(station)
            self._refresh_favorites_ui()

    def _toggle_active_favorite(self) -> None:
        if self._last_snapshot.is_on_demand:
            if self._last_snapshot.contribution is not None:
                self._toggle_queue_item(self._last_snapshot.contribution)
            return
        if self._last_snapshot.station is not None:
            self._toggle_favorite(self._last_snapshot.station)

    def _remove_favorite(self, uuid: str) -> None:
        removed = self.favorites_store.remove(uuid)
        if removed is not None:
            self._last_removed_fav = removed
            if self._favorites_panel is not None:
                self._favorites_panel.show_undo(removed[1].display_name)
            self._refresh_favorites_ui()

    def _undo_remove_favorite(self) -> None:
        if self._last_removed_fav is None:
            return
        idx, st = self._last_removed_fav
        self._last_removed_fav = None
        self.favorites_store.add(st, index=idx)
        if self._favorites_panel is not None:
            self._favorites_panel.show_undo(None)
        self._refresh_favorites_ui()

    def _rename_favorite(self, uuid: str, nickname: str) -> None:
        self.favorites_store.rename(uuid, nickname)
        self.history_store.rename_station(uuid, nickname)
        updated = self.favorites_store.get(uuid)
        if updated is not None and self._last_snapshot.station is not None and self._last_snapshot.station.uuid == uuid:
            self.last_station_store.save(updated)
            if not self.player.update_station_label(uuid, nickname):
                snap = self._last_snapshot
                self._last_snapshot = PlaybackSnapshot(
                    status=snap.status,
                    station=updated,
                    stream_title=snap.stream_title,
                    live_codec=snap.live_codec,
                    live_bitrate=snap.live_bitrate,
                    volume=snap.volume,
                    muted=snap.muted,
                    error_message=snap.error_message,
                )
        self._refresh_favorites_ui()
        self._refresh_history_ui()
        self._publish_status()

    def _move_favorite(self, from_idx: int, to_idx: int) -> None:
        self.favorites_store.move(from_idx, to_idx)
        self._refresh_favorites_ui()

    def _apply_layout_mode(self) -> None:
        """Apply Nav Rail, Explore mode, Mini-player, and Right Panel visibility."""
        is_non_geo = self._is_non_geo_view()
        hide_map = self._is_map_hidden()
        on_side_page = self._page in ("settings", "schedule")

        if self._widget_view:
            if self._search_timer_id:
                GLib.source_remove(self._search_timer_id)
                self._search_timer_id = 0
            self._remote_searching = False
            if self._window is not None:
                if self._overlay_mode:
                    self._apply_overlay_card_size(*self._overlay_card_size)
                else:
                    self._window.set_size_request(300, 110)
            if self._body_row is not None:
                self._body_row.set_visible(False)
            if self._small_header is not None:
                self._small_header.set_visible(False)
            if self._now_bar is not None:
                self._now_bar.set_visible(False)
            if self._widget_view_ctrl is not None:
                self._widget_view_ctrl.set_visible(True)
                if self._overlay_mode:
                    h = int(self._overlay_card_size[1])
                elif self._window is not None:
                    h = int(self._window.get_height() or self._window.get_default_size()[1] or 0)
                else:
                    h = 0
                if h > 0:
                    self._widget_view_ctrl.set_viewport_height(h)
            self._refresh_widget_view()
            self._sync_view_tickers()
            self._sync_mpris_polling()
            return

        if self._window is not None:
            if self._overlay_mode:
                self._apply_overlay_card_size(*self._overlay_card_size)
            elif self._small_view:
                self._window.set_size_request(320, 360)
            else:
                self._window.set_size_request(640, 460)
        if self._widget_view_ctrl is not None:
            self._widget_view_ctrl.set_visible(False)
        if self._body_row is not None:
            self._body_row.set_visible(True)
        if self._now_bar is not None:
            self._now_bar.set_visible(True)
            if self._small_view:
                self._now_bar.set_narrow(True)

        if self._small_view:
            if self._nav_rail is not None:
                self._nav_rail.set_visible(False)
            if self._small_header is not None:
                self._small_header.set_visible(True)
            if self._explore_header is not None:
                show_search_only = self._small_tab == "stations"
                self._explore_header.set_visible(show_search_only)
            for w in (self._mode_bar, self._region_btn, self._surp_btn, self._drawer_toggle_btn, self._map_opts_btn, self._cat_scroll):
                if w is not None:
                    w.set_visible(False)
            if self._search_entry is not None:
                self._search_entry.set_visible(self._small_tab == "stations")
            if self._small_tab == "favorites":
                if self._center_overlay is not None:
                    self._center_overlay.set_visible(True)
                if self._main_stack is not None:
                    self._main_stack.set_visible_child_name("library")
                if self._right_stack is not None:
                    self._right_stack.set_visible(False)
            elif self._small_tab == "stations":
                if self._center_overlay is not None:
                    self._center_overlay.set_visible(True)
                if self._main_stack is not None:
                    self._main_stack.set_visible_child_name("list")
                if self._right_stack is not None:
                    self._right_stack.set_visible(False)
            else:  # queue
                if self._center_overlay is not None:
                    self._center_overlay.set_visible(False)
                if self._right_stack is not None:
                    self._right_stack.set_visible_child_name("queue")
                    self._right_stack.set_visible(True)
        else:
            if self._nav_rail is not None:
                self._nav_rail.set_visible(True)
            if self._small_header is not None:
                self._small_header.set_visible(False)
            if self._center_overlay is not None:
                self._center_overlay.set_visible(True)
            for w in (self._mode_bar, self._region_btn, self._search_entry, self._surp_btn, self._drawer_toggle_btn, self._map_opts_btn, self._cat_scroll):
                if w is not None:
                    w.set_visible(True)

            if on_side_page:
                if self._explore_header is not None:
                    self._explore_header.set_visible(False)
                if self._main_stack is not None:
                    self._main_stack.set_visible_child_name(self._page)
            elif is_non_geo:
                if self._explore_header is not None:
                    self._explore_header.set_visible(False)
                if self._main_stack is not None:
                    self._main_stack.set_visible_child_name(self._active_view_id)
            else:
                if self._explore_header is not None:
                    self._explore_header.set_visible(True)
                if self._main_stack is not None:
                    self._main_stack.set_visible_child_name("list" if hide_map else "geo")

            show_right = False
            if self._right_panel_mode == "queue":
                show_right = True
                if self._right_stack is not None:
                    self._right_stack.set_visible_child_name("queue")
            elif self._right_panel_mode == "stations" and not on_side_page and not is_non_geo and not hide_map:
                show_right = True
                if self._right_stack is not None:
                    self._right_stack.set_visible_child_name("stations")
            if self._right_stack is not None:
                self._right_stack.set_visible(show_right)

        self._refresh_toggle_buttons()
        self._schedule_column_apply()
        self._sync_view_tickers()

    def _toggle_small_view(self) -> None:
        self._toggle_widget_view()

    def _toggle_hide_map(self) -> None:
        next_val = not self._is_map_hidden()
        self.settings_store.set("hide_map", next_val)
        self._apply_layout_mode()


    def _toggle_favorites_panel(self) -> None:
        if self._small_view:
            self._set_small_tab("favorites")
            return
        self._select_view("library")

    def _toggle_station_drawer(self) -> None:
        if self._small_view:
            self._set_small_tab("stations")
            return
        if self._is_map_hidden() and not self._is_non_geo_view():
            self._set_explore_mode("atlas")
            self._set_right_panel("stations")
            return
        if self._right_panel_mode == "stations":
            self._set_right_panel("")
        else:
            self._set_right_panel("stations")

    # --- Resizable columns ---

    @staticmethod
    def _paned_handle_width(paned: Gtk.Paned) -> int:
        child = paned.get_first_child()
        while child is not None:
            if child is not paned.get_start_child() and child is not paned.get_end_child():
                return max(1, child.measure(Gtk.Orientation.HORIZONTAL, -1)[1])
            child = child.get_next_sibling()
        return 1

    def _schedule_column_apply(self) -> None:
        if self._cols_apply_id == 0:
            self._cols_apply_id = GLib.idle_add(self._apply_column_widths_idle)

    def _apply_column_widths_idle(self) -> bool:
        # Runs after the panes' first allocation (max-position notify), after
        # window resizes and after a column is shown again.
        self._cols_apply_id = 0
        if self._cols_pointer_down:
            return GLib.SOURCE_REMOVE  # the user is dragging a divider; don't fight it
        if self._apply_column_widths():
            self._cols_ready = True
        return GLib.SOURCE_REMOVE

    def _column_targets(self, total: int, left_vis: bool, right_vis: bool,
                        hl: int, hr: int) -> tuple[int, int]:
        """Pixel widths for the side columns; unset ones give the map generous space."""
        # Unset width: room for the full tab names when the window is wide enough
        left_cap = max(256, self._favorites_panel.header_width()) if self._favorites_panel is not None else 256
        left = self._left_w or min(left_cap, max(FAVORITES_MIN_WIDTH, total * 27 // 100))
        right = self._right_w or min(310, max(DRAWER_MIN_WIDTH, total // 4))
        left = max(FAVORITES_MIN_WIDTH, left) if left_vis else 0
        right = max(DRAWER_MIN_WIDTH, right) if right_vis else 0
        room = total - (hl if left_vis else 0) - (hr if right_vis else 0) - CENTER_MIN_WIDTH
        if left + right > room > 0:
            # Window too small for the saved widths: shrink both proportionally
            # for display only; the saved widths come back when there is room.
            scale = room / (left + right)
            if left_vis:
                left = max(FAVORITES_MIN_WIDTH, int(left * scale))
            if right_vis:
                right = max(DRAWER_MIN_WIDTH, int(right * scale))
        return left, right

    def _apply_column_widths(self) -> bool:
        outer = self._cols_outer
        if outer is None or self._right_stack is None or self._center_overlay is None:
            return False
        total = outer.get_width()
        if total <= 0:
            return False  # not allocated yet
        center_vis = self._center_overlay.get_visible()
        right_vis = self._right_stack.get_visible()
        if not (center_vis and right_vis):
            return True
        handle_w = self._paned_handle_width(outer)
        right = self._right_w or min(330, max(DRAWER_MIN_WIDTH, total * 28 // 100))
        right = max(DRAWER_MIN_WIDTH, right)
        max_right = max(DRAWER_MIN_WIDTH, total - handle_w - CENTER_MIN_WIDTH)
        right = min(right, max_right)
        pos = max(0, total - handle_w - right)
        self._cols_applying = True
        try:
            outer.set_position(pos)
        finally:
            self._cols_applying = False
        return True

    def _on_window_width(self, width: int) -> None:
        """Window width changed (also below the content's natural width): compact layouts."""
        extended = width >= 960
        if self._nav_rail is not None and extended != self._nav_extended:
            self._nav_extended = extended
            self._nav_rail.set_size_request(164 if extended else 52, -1)
            if self._brand_lbl is not None:
                self._brand_lbl.set_visible(extended)
            for _nav_id, (btn, icon_txt, label_txt) in self._nav_buttons.items():
                btn.set_label(f"{icon_txt}  {label_txt}" if extended else icon_txt)
                child = btn.get_child()
                if isinstance(child, Gtk.Label):
                    child.set_xalign(0.0 if extended else 0.5)
            if self._shortcuts_lbl is not None:
                self._shortcuts_lbl.set_text(f"?  {_('Shortcuts')}" if extended else "?")
                self._shortcuts_lbl.set_xalign(0.0 if extended else 0.5)
        if self._now_bar is not None:
            self._now_bar.set_compact(width < NOW_BAR_COMPACT_WIDTH)
            self._now_bar.set_narrow(self._small_view or width < 680)
        if self._settings_page is not None:
            self._settings_page.set_compact(width < SETTINGS_COMPACT_WIDTH)
        self._schedule_column_apply()

    def _on_window_pointer_event(self, ctrl: Gtk.EventControllerLegacy, _event) -> bool:
        # PyGObject may pass None for the event argument; the controller has it.
        event = ctrl.get_current_event()
        if event is None:
            return False
        kind = event.get_event_type()
        if kind in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.TOUCH_BEGIN):
            self._cols_pointer_down = True
        elif kind in (Gdk.EventType.BUTTON_RELEASE, Gdk.EventType.TOUCH_END, Gdk.EventType.TOUCH_CANCEL):
            self._cols_pointer_down = False
        return False

    def _on_column_position(self, paned: Gtk.Paned, _pspec, side: str) -> None:
        """Remember a width only when the user dragged a divider.

        GTK also moves the position on window resizes and when we restore
        widths; only moves while a mouse button is held count.
        """
        if self._cols_applying or not self._cols_ready or not self._cols_pointer_down:
            return
        if paned.get_start_child() is None or paned.get_end_child() is None:
            return
        if not (paned.get_start_child().get_visible() and paned.get_end_child().get_visible()):
            return
        if side == "left":
            self._left_w = max(FAVORITES_MIN_WIDTH, paned.get_position())
        else:
            # Clamp saved drawer width with the same CENTER_MIN_WIDTH limit used on restore.
            total_w = paned.get_width()
            handle_w = self._paned_handle_width(paned)
            max_right = max(DRAWER_MIN_WIDTH, total_w - handle_w - CENTER_MIN_WIDTH)
            raw_right = total_w - handle_w - paned.get_position()
            self._right_w = max(DRAWER_MIN_WIDTH, min(max_right, raw_right))
        if self._cols_save_id:
            GLib.source_remove(self._cols_save_id)
        self._cols_save_id = GLib.timeout_add(400, self._save_column_widths)
        self._update_skin_hud_mode()

    def _save_column_widths(self) -> bool:
        self._cols_save_id = 0
        self.settings_store.update({"left_width": int(self._left_w), "right_width": int(self._right_w)})
        return GLib.SOURCE_REMOVE

    # --- Ask AI ---

    def _ready_ai_helpers(self) -> list[dict[str, Any]]:
        return [h for h in self._ai_helpers if h.get("ready", h.get("signed_in")) is True]

    def _ai_enabled_effective(self) -> bool:
        return ai_effective(self.settings_store.get("ai_enabled"), self._ready_ai_helpers())

    def _active_ai_helper(self) -> dict[str, Any] | None:
        preferred = str(self.settings_store.get("ai_helper") or "").strip()
        hid = choose_helper(preferred, self._ai_helpers)
        if not hid:
            return None
        for h in self._ai_helpers:
            if h.get("id") == hid:
                return h
        return None

    def _refresh_ai_helpers_async(self) -> None:
        if self._ai_helpers_loading:
            return
        self._ai_helpers_loading = True
        self._sync_ai_ui()

        def worker() -> list[dict[str, Any]]:
            return helper_states()

        def done(result: Any, error: BaseException | None) -> None:
            helpers = result if (error is None and isinstance(result, list)) else []
            GLib.idle_add(self._on_ai_helpers_loaded, helpers)

        run_in_background(worker, done)

    def _helper_consent_key(self, helper: dict[str, Any] | None) -> str:
        """The saved-favorites consent key of a helper: its id, the one endpoint its sends reach
        (helper_endpoint: "127.0.0.1:8080" for a model server, the address the consent dialog named;
        "agent" for an AI agent) and "|approved", stored when the user approved exactly this helper in
        a dialog that named its destination and the forwarding warning. Any helper can be approved (no
        locality test). Older keys ("<id>|local" of 0.7.10 and before, "<id>|approved" of 0.7.11 to
        0.7.13, not bound to an endpoint) never match: asked again.
        Since 0.7.15 there is no key for a model server at all (can_share_favorites): what answers at
        a loopback address cannot be identified beyond its account, so such a consent could only
        follow the address. Stored server consents no longer match and are cleared
        (_reconcile_favorites_consent); plugin_ai.ask(approved=...) refuses a server model anyway."""
        hid = str(helper.get("id") or "").strip() if isinstance(helper, dict) else ""
        if not hid or not can_share_favorites(hid):
            return ""                     # a model server is never approved for saved favorites
        return f"{hid}|{helper_endpoint(helper)}|approved"

    def _effective_share_favorites(self, active_helper: dict[str, Any] | None = None) -> bool:
        """Favorites sharing is only active when the user approved exactly the active helper for it."""
        if self.settings_store.get("ai_share_favorites") is not True:
            return False
        helper = self._active_ai_helper() if active_helper is None else active_helper
        active_key = self._helper_consent_key(helper)
        consented_key = str(self.settings_store.get("ai_share_favorites_helper") or "").strip()
        return bool(active_key) and consented_key == active_key

    def _reconcile_favorites_consent(self) -> None:
        """Clear saved favorites consent whenever the active helper no longer matches the confirmed helper."""
        if self.settings_store.get("ai_share_favorites") is not True:
            return
        if not self._effective_share_favorites():
            self.settings_store.update({"ai_share_favorites": False, "ai_share_favorites_helper": ""})

    def _revoke_favorites_consent(self) -> None:
        """A favorites request to a helper that was not approved was refused (never expected): turn
        favorites sharing off."""
        self.settings_store.update({"ai_share_favorites": False, "ai_share_favorites_helper": ""})
        self._sync_ai_ui()

    def _on_ai_helpers_loaded(self, helpers: list[dict[str, Any]]) -> bool:
        self._ai_helpers_loading = False
        self._ai_helpers = helpers
        self._reconcile_favorites_consent()
        self._sync_ai_ui()
        return False

    def _sync_ai_ui(self) -> None:
        enabled = self._ai_enabled_effective()
        active_helper = self._active_ai_helper()
        token_hint = self.settings_store.get("ai_token_hint") is not False
        typed_only = bool(self.settings_store.get("ai_typed_only", False))
        share_favorites = self._effective_share_favorites(active_helper)

        ask_tab = self._tab_buttons.get("ask_ai")
        if ask_tab is not None:
            ask_tab.set_visible(enabled)
        if self._now_bar is not None:
            self._now_bar.set_ai_enabled(enabled)
        if self._topic_view is not None:
            self._topic_view.set_ai_enabled(enabled)
        if self._ask_ai_view is not None:
            self._ask_ai_view.set_helper_state(
                active_helper,
                helpers=self._ai_helpers,
                selected_helper_id=str(self.settings_store.get("ai_helper") or ""),
                token_hint_enabled=token_hint,
                helpers_loading=self._ai_helpers_loading,
            )
            self._ask_ai_view.set_privacy_state(
                typed_only=typed_only,
                share_favorites=share_favorites,
            )
        if self._settings_page is not None:
            self._settings_page.set_ai_state(
                helpers=self._ai_helpers,
                loading=self._ai_helpers_loading,
                ai_enabled=self.settings_store.get("ai_enabled"),
                current_helper=str(self.settings_store.get("ai_helper") or ""),
                token_hint=token_hint,
                typed_only=typed_only,
                share_favorites=share_favorites,
                active_helper=active_helper,
            )
        if not enabled:
            if self._ask_runner.busy:
                self._on_ask_ai_cancel()
            if self._active_view_id == "ask_ai":
                self._select_view("atlas", animate=False, keep_settings=True)

    def _verified_public_stations(self) -> dict[str, RadioStation]:
        """Stations with verified public catalog provenance (never favorites, history, or imports)."""
        verified: dict[str, RadioStation] = {}
        for pool in (self._all_stations, self._remote_hits):
            for st in pool:
                if st.uuid and not st.uuid.startswith("custom-") and st.name:
                    verified.setdefault(st.uuid, st)
        return verified

    def _current_ai_context(self) -> dict[str, Any]:
        topic_q = self._topic_view.current_query().query if self._topic_view is not None else ""
        # Only include live station & recent-song metadata proven against the public catalog
        ctx = build_radio_context(
            self._last_snapshot,
            recent_songs=self.song_log_store.items[:6],
            current_topic_query=topic_q,
            language=current_language(),
            include_private_names=False,
            verified_stations=self._verified_public_stations(),
        )
        # Never reuse programme-only favorites consent for playlists or streaming items.
        ctx["include_private_playlists"] = False
        return ctx

    def _sync_ai_context(self) -> None:
        if self._ask_ai_view is not None:
            self._ask_ai_view.set_context(self._current_ai_context())

    def _open_ask_ai_now_playing(self) -> None:
        if not self._ai_enabled_effective():
            return
        self._select_view("ask_ai")
        if self._ask_ai_view is not None:
            self._sync_ai_context()
            self._ask_ai_view.open_with("now_playing")

    def _open_ask_ai_from_topics(self, current_query: str) -> None:
        if not self._ai_enabled_effective():
            return
        self._select_view("ask_ai")
        if self._ask_ai_view is not None:
            self._sync_ai_context()
            self._ask_ai_view.open_with("topics", prompt=current_query)

    def _open_ask_ai_playlists(self) -> None:
        if not self._ai_enabled_effective():
            return
        self._select_view("ask_ai")
        if self._ask_ai_view is not None:
            self._sync_ai_context()
            self._ask_ai_view.open_with("playlists")

    def _find_playlist_by_name(self, name: str):
        norm = str(name or "").strip().lower()
        if not norm:
            return None
        for pl in self.playlists_store.playlists:
            if pl.name.strip().lower() == norm:
                return pl
        return None

    def _record_playlist_undo(self, res: PlaylistCommandResult) -> None:
        if res.ok and res.undo_token is not None:
            self._last_playlist_undo_token = res.undo_token

    def _undo_playlist_token(self, token: PlaylistUndoToken | None = None) -> PlaylistCommandResult:
        tok = token or self._last_playlist_undo_token
        if tok is None:
            return PlaylistCommandResult(ok=False, error_code="empty", message=_("Nothing to undo."))
        res = self.playlists_store.undo(tok)
        if res.ok:
            if self._last_playlist_undo_token is tok or (
                self._last_playlist_undo_token is not None
                and self._last_playlist_undo_token.playlist_id == tok.playlist_id
                and self._last_playlist_undo_token.expected_post_revision == tok.expected_post_revision
            ):
                self._last_playlist_undo_token = None
            if self._active_playlist_id == tok.playlist_id and self.playlists_store.by_id(tok.playlist_id) is None:
                self._active_playlist_id = None
                self._active_playlist_entry_id = None
            self._refresh_playlists_ui()
        return res

    def _spotify_queue_summary(self, playlist_id: str) -> tuple[int, int, int]:
        pl = self.playlists_store.by_id(playlist_id)
        if pl is None:
            return (0, 0, 0)
        eligible = sum(
            1
            for e in pl.items
            if e.kind == "streaming"
            and e.streaming is not None
            and e.streaming.provider == "spotify"
            and (e.streaming.uri.startswith("spotify:track:") or e.streaming.uri.startswith("spotify:episode:"))
        )
        return (eligible, min(25, eligible), len(pl.items) - eligible)

    def _search_playlist_candidates(
        self,
        *,
        target_playlist_id: str | None = None,
        artists: tuple[str, ...] | list[str] = (),
        titles: tuple[str, ...] | list[str] = (),
        genres: tuple[str, ...] | list[str] = (),
        tracks: tuple[Any, ...] | list[Any] = (),
        podcast_queries: tuple[str, ...] | list[str] = (),
        streaming_queries: tuple[str, ...] | list[str] = (),
        providers: tuple[str, ...] | list[str] = (),
        limit: int = 15,
    ) -> dict[str, Any]:
        """Balanced track-focused search across Spotify, Apple Music / public iTunes, and Podcasts."""
        target_limit = max(1, min(30, int(limit or 15)))
        prov_set = set(providers) if providers else {"spotify", "apple_music", "podcasts"}
        want_sp = "spotify" in prov_set and self.spotify_client.is_connected()
        want_am = "apple_music" in prov_set
        want_pod = "podcasts" in prov_set
        existing_keys: set[str] = set()
        if target_playlist_id:
            pl = self.playlists_store.by_id(target_playlist_id)
            if pl is not None:
                existing_keys = {e.dedupe_key for e in pl.items}

        errors: list[str] = []
        used_public_apple = False
        buckets: list[list[dict[str, Any]]] = []
        max_calls = 18
        calls = 0

        def _music_bucket(*, artist: str = "", title: str = "", genre: str = "", query: str = "", per_prov: int = 6, match_label: str = "") -> list[dict[str, Any]]:
            nonlocal calls, used_public_apple
            sp_rows: list[dict[str, Any]] = []
            am_rows: list[dict[str, Any]] = []
            if want_sp and calls < max_calls:
                calls += 1
                try:
                    for item in self.spotify_client.search_tracks(
                        artist=artist, title=title, genre=genre, query=query, limit=min(10, per_prov)
                    ):
                        entry = AudioPlaylistEntry.from_streaming(item)
                        sp_rows.append(
                            {
                                "entry": entry,
                                "source_label": "Spotify",
                                "match_label": match_label,
                                "already_saved": entry.dedupe_key in existing_keys,
                                "is_public_catalog": False,
                            }
                        )
                except Exception:
                    errors.append("Spotify search failed")

            if want_am and calls < max_calls:
                calls += 1
                rows: list[StreamingItem] = []
                from_pub = False
                if self.apple_music_client.is_configured():
                    try:
                        rows = self.apple_music_client.search_tracks(
                            artist=artist, title=title, genre=genre, query=query, limit=min(10, per_prov)
                        )
                    except Exception:
                        rows = []
                if not rows:
                    from_pub = True
                    try:
                        rows = self.apple_music_client.search_public_itunes_tracks(
                            artist=artist, title=title, genre=genre, query=query, limit=min(10, per_prov)
                        )
                    except Exception:
                        errors.append("Apple Music search failed")
                if from_pub and rows:
                    used_public_apple = True
                lbl = "Apple Music · Public" if from_pub else "Apple Music"
                for item in rows:
                    entry = AudioPlaylistEntry.from_streaming(item)
                    am_rows.append(
                        {
                            "entry": entry,
                            "source_label": lbl,
                            "match_label": match_label,
                            "already_saved": entry.dedupe_key in existing_keys,
                            "is_public_catalog": from_pub,
                        }
                    )

            merged: list[dict[str, Any]] = []
            for i in range(max(len(sp_rows), len(am_rows))):
                if i < len(sp_rows):
                    merged.append(sp_rows[i])
                if i < len(am_rows):
                    merged.append(am_rows[i])
            return merged

        for spec in tracks:
            if calls >= max_calls:
                break
            b = _music_bucket(
                artist=getattr(spec, "artist", ""),
                title=getattr(spec, "title", ""),
                per_prov=3,
                match_label=f"{getattr(spec, 'artist', '')} – {getattr(spec, 'title', '')}",
            )
            if b:
                buckets.append(b)
        for title in titles:
            if calls >= max_calls:
                break
            b = _music_bucket(title=title, per_prov=4, match_label=title)
            if b:
                buckets.append(b)
        per_artist = max(3, min(10, ((target_limit + max(1, len(artists)) - 1) // max(1, len(artists))) + 2))
        for artist in artists:
            if calls >= max_calls:
                break
            b = _music_bucket(artist=artist, per_prov=per_artist, match_label=artist)
            if b:
                buckets.append(b)
        per_genre = max(3, min(10, ((target_limit + max(1, len(genres)) - 1) // max(1, len(genres))) + 2))
        for genre in genres:
            if calls >= max_calls:
                break
            b = _music_bucket(genre=genre, per_prov=per_genre, match_label=genre)
            if b:
                buckets.append(b)
        for q in streaming_queries:
            if calls >= max_calls:
                break
            b = _music_bucket(query=q, per_prov=6, match_label=q)
            if b:
                buckets.append(b)
        if want_pod:
            for q in podcast_queries:
                if calls >= max_calls:
                    break
                calls += 1
                try:
                    res = self.topic_aggregator.search(TopicSearchQuery(query=q, broadcaster="Podcasts", limit=5))
                    pb: list[dict[str, Any]] = []
                    for ep in res.items[:5]:
                        entry = AudioPlaylistEntry.from_podcast_episode(ep)
                        pb.append(
                            {
                                "entry": entry,
                                "source_label": "Podcast",
                                "match_label": q,
                                "already_saved": entry.dedupe_key in existing_keys,
                                "is_public_catalog": False,
                            }
                        )
                    if pb:
                        buckets.append(pb)
                except Exception:
                    errors.append("Podcast search failed")

        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        rnd = 0
        progressed = True
        while len(out) < target_limit and progressed:
            progressed = False
            for b in buckets:
                if rnd < len(b):
                    progressed = True
                    cand = b[rnd]
                    dk = cand["entry"].dedupe_key
                    if dk not in seen:
                        seen.add(dk)
                        out.append(cand)
                        if len(out) >= target_limit:
                            break
            rnd += 1

        return {
            "candidates": out,
            "errors": list(dict.fromkeys(errors)),
            "used_public_apple_catalog": used_public_apple,
        }

    def _handle_undo_playlist_click(self) -> None:
        res = self._undo_playlist_token()
        self._show_toast(_("Undone.") if res.ok else (res.message or _("Nothing to undo.")), 3000)

    def _open_playlist_builder(
        self,
        *,
        initial_action: PlaylistAction | None = None,
        target_playlist_id: str | None = None,
        on_saved: Callable[[Any], None] | None = None,
    ) -> None:
        from ui.playlist_builder_dialog import PlaylistBuilderDialog

        def _audition(entry: AudioPlaylistEntry) -> None:
            if entry.kind == "podcast_episode" and entry.contribution is not None:
                self._play_contribution(entry.contribution)
            elif entry.streaming is not None:
                self._play_streaming_item(entry.streaming)

        def _on_done(res: Any) -> None:
            self._record_playlist_undo(res)
            self._refresh_playlists_ui()
            if on_saved is not None:
                on_saved(res)
            cap_skipped = int(getattr(res, "skipped_capacity", 0) or 0)
            if cap_skipped > 0:
                self._show_toast(
                    _("Saved {0} items ({1} skipped: playlist limit reached).").format(
                        res.affected_count, cap_skipped
                    ),
                    4000,
                )
            else:
                self._show_toast(_("Playlist saved."), 3000)

        dlg = PlaylistBuilderDialog(
            parent=None if self._overlay_mode else self._window,
            playlists=self.playlists_store.playlists,
            spotify_connected=self.spotify_client.is_connected(),
            apple_api_configured=self.apple_music_client.is_configured(),
            on_search=self._search_playlist_candidates,
            on_commit_create=lambda name, entries: self.playlists_store.create_with_entries(name, entries),
            on_commit_append=lambda pid, entries: self.playlists_store.append_entries(pid, entries),
            on_audition=_audition,
            initial_action=initial_action,
            target_playlist_id=target_playlist_id,
            on_done=_on_done,
        )
        self._yield_overlay_for_dialog(dlg)
        dlg.present()

    def _confirm_send_playlist_to_spotify_queue(self, playlist_id: str) -> None:
        from ui.playlists_panel import _confirm_dialog

        pl = self.playlists_store.by_id(playlist_id)
        if pl is None:
            return
        elig, batch, skipped = self._spotify_queue_summary(pl.id)
        if elig == 0:
            self._show_toast(_("No Spotify tracks or episodes in this playlist."), 3000)
            return
        lines = [_("{0} Spotify items ready to queue.").format(batch)]
        if elig > 25:
            lines.append(_("First 25 of {0} eligible items will be sent.").format(elig))
        if skipped > 0:
            lines.append(_("{0} non-Spotify items will be skipped.").format(skipped))
        _confirm_dialog(
            self._window,
            title=_("Send to Spotify Queue"),
            body="\n".join(lines),
            confirm_label=_("Queue on Spotify"),
            on_confirm=lambda: self._send_playlist_to_spotify_queue(pl.id),
        )

    def _apply_ai_playlist_action_ui(
        self,
        action: PlaylistAction,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        from ui.playlists_panel import _confirm_dialog, _pick_playlist_dialog, _prompt_name_dialog

        if action.action in ("create", "add_items"):
            self._open_playlist_builder(
                initial_action=action,
                on_saved=lambda _res: on_done(True, "") if on_done is not None else None,
            )
            if on_done is not None:
                on_done(False, "")
            return

        if action.action == "undo":
            self._apply_ai_playlist_action(action, on_done)
            return

        matches = (
            self.playlists_store.find_by_name(action.target_playlist)
            if action.target_playlist
            else self.playlists_store.playlists
        )
        if not matches:
            self._show_toast(_('Playlist "{0}" not found.').format(action.target_playlist), 3000)
            if on_done is not None:
                on_done(False, "")
            return

        def _with_target(pl: AudioPlaylist) -> None:
            if action.action in ("delete", "clear"):
                is_del = action.action == "delete"
                body = (
                    _('Delete "{0}" ({1} items)?').format(pl.name, len(pl.items))
                    if is_del
                    else _('Remove all {0} items from "{1}"?').format(len(pl.items), pl.name)
                )

                def _exec() -> None:
                    res = (
                        self.playlists_store.delete_playlist_checked(pl.id, expected_revision=pl.revision)
                        if is_del
                        else self.playlists_store.clear_playlist(pl.id, expected_revision=pl.revision)
                    )
                    if res.ok:
                        self._record_playlist_undo(res)
                        if is_del and self._active_playlist_id == pl.id:
                            self._active_playlist_id = None
                            self._active_playlist_entry_id = None
                        elif self._active_playlist_id == pl.id:
                            self._active_playlist_entry_id = None
                    self._refresh_playlists_ui()
                    msg = (
                        _('Deleted "{0}"').format(pl.name)
                        if is_del and res.ok
                        else (_('Cleared "{0}"').format(pl.name) if res.ok else (res.message or _("Could not update playlist.")))
                    )
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(res.ok, msg)

                _confirm_dialog(
                    self._window,
                    title=_("Confirm playlist change"),
                    body=body,
                    confirm_label=_("Delete") if is_del else _("Clear"),
                    on_confirm=_exec,
                )
                if on_done is not None:
                    on_done(False, "")
                return

            if action.action == "remove_items":
                needles = {t.strip().lower() for t in action.item_titles if t.strip()}
                matched = [e for e in pl.items if e.title.strip().lower() in needles]
                if not matched:
                    self._show_toast(_("No matching items found to remove."), 3000)
                    if on_done is not None:
                        on_done(False, "")
                    return
                preview = "\n".join(f"• {e.title}" for e in matched[:8])

                def _exec_rm() -> None:
                    res = self.playlists_store.remove_entries_by_ids(
                        pl.id, {e.id for e in matched}, expected_revision=pl.revision
                    )
                    if res.ok:
                        self._record_playlist_undo(res)
                    self._refresh_playlists_ui()
                    msg = (
                        _('Removed {0} items from "{1}"').format(res.affected_count, pl.name)
                        if res.ok
                        else (res.message or _("Could not update playlist."))
                    )
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(res.ok, msg)

                _confirm_dialog(
                    self._window,
                    title=_("Remove selected items"),
                    body=f"{_('Remove {0} items from \"{1}\"?').format(len(matched), pl.name)}\n\n{preview}",
                    confirm_label=_("Remove"),
                    on_confirm=_exec_rm,
                )
                if on_done is not None:
                    on_done(False, "")
                return

            if action.action == "rename":
                def _exec_rename(new_name: str) -> None:
                    res = self.playlists_store.rename_playlist_checked(pl.id, new_name)
                    if res.ok:
                        self._record_playlist_undo(res)
                    self._refresh_playlists_ui()
                    msg = (
                        _('Renamed "{0}" to "{1}"').format(pl.name, new_name)
                        if res.ok
                        else _("Could not rename playlist.")
                    )
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(res.ok, msg)

                _prompt_name_dialog(
                    self._window,
                    title=_("Rename playlist"),
                    initial=action.new_name or pl.name,
                    confirm_label=_("Save"),
                    on_submit=_exec_rename,
                )
                if on_done is not None:
                    on_done(False, "")
                return

            if action.action == "duplicate":
                def _exec_dup(copy_name: str) -> None:
                    res = self.playlists_store.duplicate_playlist(pl.id, copy_name)
                    if res.ok:
                        self._record_playlist_undo(res)
                    self._refresh_playlists_ui()
                    msg = (
                        _('Duplicated "{0}" as "{1}"').format(pl.name, copy_name)
                        if res.ok
                        else _("Could not duplicate playlist.")
                    )
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(res.ok, msg)

                _prompt_name_dialog(
                    self._window,
                    title=_("Duplicate playlist"),
                    initial=action.new_name or f"{pl.name} (Copy)",
                    confirm_label=_("Duplicate"),
                    on_submit=_exec_dup,
                )
                if on_done is not None:
                    on_done(False, "")
                return

            if action.action == "reorder":
                if action.from_index is not None and action.to_index is not None:
                    res = self.playlists_store.move_entry_checked(
                        pl.id, action.from_index - 1, action.to_index - 1
                    )
                    if res.ok:
                        self._record_playlist_undo(res)
                    self._refresh_playlists_ui()
                    msg = _('Reordered "{0}"').format(pl.name) if res.ok else _("Could not update playlist.")
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(res.ok, msg)
                    return
                res = self.playlists_store.sort_entries_checked(pl.id, action.order)
                if res.ok:
                    self._record_playlist_undo(res)
                self._refresh_playlists_ui()
                msg = (
                    _('Sorted "{0}"').format(pl.name)
                    if res.ok
                    else _("Playlist already has fewer than 2 items.")
                )
                self._show_toast(msg, 3000)
                if on_done is not None:
                    on_done(res.ok, msg)
                return

            if action.action == "play":
                if not pl.items:
                    msg = _("This playlist is empty.")
                    self._show_toast(msg, 3000)
                    if on_done is not None:
                        on_done(False, msg)
                    return
                self._play_playlist_entry(pl.id, pl.items[0].id)
                msg = _('Playing "{0}"').format(pl.name)
                self._refresh_playlists_ui()
                self._show_toast(msg, 3000)
                if on_done is not None:
                    on_done(True, msg)
                return

            if action.action == "send_to_spotify_queue":
                self._confirm_send_playlist_to_spotify_queue(pl.id)
                if on_done is not None:
                    on_done(False, "")
                return

            self._apply_ai_playlist_action(action, on_done)

        if len(matches) == 1:
            _with_target(matches[0])
        else:
            _pick_playlist_dialog(
                self._window,
                matches,
                title=_("Select playlist"),
                on_pick=_with_target,
            )
            if on_done is not None:
                on_done(False, "")

    def _apply_ai_playlist_action(
        self,
        action: PlaylistAction,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        def _finish(ok: bool, msg: str) -> None:
            self._refresh_playlists_ui()
            self._show_toast(msg, 3500)
            if on_done is not None:
                on_done(ok, msg)

        if action.action == "undo":
            res = self._undo_playlist_token()
            _finish(res.ok, _("Undone.") if res.ok else (res.message or _("Nothing to undo.")))
            return

        if action.action == "rename":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            res = self.playlists_store.rename_playlist_checked(pl.id, action.new_name)
            self._record_playlist_undo(res)
            _finish(res.ok, _('Renamed "{0}" to "{1}"').format(pl.name, action.new_name) if res.ok else _("Could not rename playlist."))
            return

        if action.action == "duplicate":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            copy_name = action.new_name or f"{pl.name} (Copy)"
            res = self.playlists_store.duplicate_playlist(pl.id, copy_name)
            self._record_playlist_undo(res)
            _finish(res.ok, _('Duplicated "{0}" as "{1}"').format(pl.name, copy_name) if res.ok else _("Could not duplicate playlist."))
            return

        if action.action == "delete":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            res = self.playlists_store.delete_playlist_checked(pl.id)
            if not res.ok:
                _finish(False, _("Could not delete playlist."))
                return
            self._record_playlist_undo(res)
            if self._active_playlist_id == pl.id:
                self._active_playlist_id = None
                self._active_playlist_entry_id = None
            _finish(True, _('Deleted "{0}"').format(pl.name))
            return

        if action.action == "clear":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            res = self.playlists_store.clear_playlist(pl.id)
            if res.ok:
                self._record_playlist_undo(res)
                if self._active_playlist_id == pl.id:
                    self._active_playlist_entry_id = None
            _finish(res.ok, _('Cleared "{0}"').format(pl.name) if res.ok else _("Could not update playlist."))
            return

        if action.action == "remove_items":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            needles = {t.strip().lower() for t in action.item_titles if t.strip()}
            match_ids = {e.id for e in pl.items if e.title.strip().lower() in needles}
            if not match_ids:
                _finish(False, _("No matching items found to remove."))
                return
            res = self.playlists_store.remove_entries_by_ids(pl.id, match_ids)
            if res.ok:
                self._record_playlist_undo(res)
                if self._active_playlist_id == pl.id and self._active_playlist_entry_id in match_ids:
                    self._active_playlist_entry_id = None
            _finish(res.ok, _('Removed {0} items from "{1}"').format(res.affected_count, pl.name) if res.ok else _("Could not update playlist."))
            return

        if action.action == "reorder":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            if action.from_index is not None and action.to_index is not None:
                res = self.playlists_store.move_entry_checked(pl.id, action.from_index - 1, action.to_index - 1)
                if res.ok:
                    self._record_playlist_undo(res)
                _finish(res.ok, _('Reordered "{0}"').format(pl.name) if res.ok else _("Could not update playlist."))
                return
            res = self.playlists_store.sort_entries_checked(pl.id, action.order)
            if res.ok:
                self._record_playlist_undo(res)
            _finish(res.ok, _('Sorted "{0}"').format(pl.name) if res.ok else _("Playlist already has fewer than 2 items."))
            return

        if action.action == "play":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            if not pl.items:
                _finish(False, _("This playlist is empty."))
                return
            self._play_playlist_entry(pl.id, pl.items[0].id)
            _finish(True, _('Playing "{0}"').format(pl.name))
            return

        if action.action == "send_to_spotify_queue":
            pl = self._find_playlist_by_name(action.target_playlist)
            if pl is None:
                _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                return
            self._send_playlist_to_spotify_queue(pl.id)
            if on_done is not None:
                on_done(True, "")
            return

        # create / add_items: resolved via PlaylistBuilderDialog in normal UI;
        # this fallback uses balanced search + single atomic write when called headlessly.
        def _worker() -> dict[str, Any]:
            target_pl = self._find_playlist_by_name(action.target_playlist) if action.action == "add_items" else None
            return self._search_playlist_candidates(
                target_playlist_id=target_pl.id if target_pl is not None else None,
                artists=action.artists,
                titles=action.titles,
                genres=action.genres,
                tracks=action.tracks,
                podcast_queries=action.podcast_queries,
                streaming_queries=action.streaming_queries,
                providers=action.providers,
                limit=action.limit,
            )

        def _done(result: Any, _err: BaseException | None) -> None:
            cands = (result or {}).get("candidates", []) if isinstance(result, dict) else []
            entries = [c["entry"] for c in cands if not c.get("already_saved")]

            def _apply() -> bool:
                if action.action == "create":
                    nm = action.name or _("New playlist")
                    res = self.playlists_store.create_with_entries(nm, entries)
                    self._record_playlist_undo(res)
                    msg = (
                        _('Created "{0}" ({1} items)').format(nm, res.affected_count)
                        if res.ok and res.affected_count > 0
                        else (_('Created "{0}"').format(nm) if res.ok else _("Could not create playlist."))
                    )
                    _finish(res.ok, msg)
                    return False

                pl = self._find_playlist_by_name(action.target_playlist)
                if pl is None:
                    _finish(False, _('Playlist "{0}" not found.').format(action.target_playlist))
                    return False
                res = self.playlists_store.append_entries(pl.id, entries)
                self._record_playlist_undo(res)
                _finish(
                    res.ok,
                    _('Added {0} items to "{1}"').format(res.affected_count, pl.name)
                    if res.ok
                    else _("No matching items found to add."),
                )
                return False

            GLib.idle_add(_apply)

        run_in_background(_worker, _done)

    def _on_ask_ai_dismiss_token_hint(self, forever: bool) -> None:
        if forever:
            self.settings_store.set("ai_token_hint", False)
            self._sync_ai_ui()

    def _on_ask_ai_submit(self, category: str, prompt: str) -> None:
        if self._ask_ai_view is None or self._ask_runner.busy or self._ask_cancelling:
            return
        if category == "programme":
            self._on_programme_ask(prompt)
            return
        helper = self._active_ai_helper()
        if helper is None:
            if self._ai_helpers_loading:
                self._ask_ai_view.set_error(_("Scanning installed AI agents and model servers…"))
                return
            preferred = str(self.settings_store.get("ai_helper") or "").strip()
            offline = offline_choice_text(preferred, self._ai_helpers) if preferred else None
            if offline:     # a chosen helper that is not ready: an error, never another helper
                self._ask_ai_view.set_error(offline, show_settings_link=True)
                return
            self._ask_ai_view.set_error(
                _("No AI helper is ready. Sign in to an agent or start llama-server, LM Studio or Ollama in Settings › AI."),
                show_settings_link=True,
            )
            return

        helper_id = str(helper.get("id") or "")
        typed_only = bool(self.settings_store.get("ai_typed_only", False))
        ctx = None if typed_only else self._current_ai_context()
        lang = current_language()
        catalog_hint = (
            None
            if typed_only
            else [
                f"{st.name} ({st.country})" if st.country else st.name
                for st in self._all_stations[:15]
                if not st.uuid.startswith("custom-")
            ]
        )

        self._ask_ai_gen += 1
        gen = self._ask_ai_gen
        self._ask_cancelling = False
        self._ask_ai_view.set_error(None)
        self._ask_ai_view.set_running(True)

        def worker() -> tuple[RadioAiAnswer, list[StreamingItem]]:
            ans = ask_radio_ai(
                self._ask_runner,
                helper_id=helper_id,
                category=category,
                user_prompt=prompt,
                context=ctx,
                language=lang,
                catalog_hint=catalog_hint,
                web=False,
                typed_only=typed_only,
            )
            # Never send Ask AI prompts to remote Spotify/Apple APIs without explicit consent;
            # match local saved streaming favorites only when typed-only mode is off.
            stream_hits: list[StreamingItem] = []
            if not typed_only:
                stream_hits = search_configured_streaming(
                    prompt,
                    spotify_client=None,
                    apple_client=None,
                    favorites_store=self.streaming_favorites_store,
                    limit=8,
                )
            return ans, stream_hits

        def done(result: Any, error: BaseException | None) -> None:
            GLib.idle_add(self._on_ask_ai_done, gen, prompt, result, error)

        self._ask_worker_thread = run_in_background(worker, done)

    # --- Ask AI: Programme & schedule (radio/programme_ai.py; works without a helper, too) ---

    def _on_programme_ask(self, prompt: str, *, interp: Any = None, pick_key: str | None = None,
                          pick_entry: str | None = None) -> None:
        view = self._ask_ai_view
        if view is None or (self._ask_worker_thread is not None and self._ask_worker_thread.is_alive()):
            return
        helper = self._active_ai_helper() if interp is None else None
        helper_id = str(helper.get("id") or "") if helper else ""
        typed_only = bool(self.settings_store.get("ai_typed_only", False))
        # saved favorites only ever go to the helper the user approved for them (by id, after a consent
        # that named its destination and the forwarding warning); never on a locality test
        share_favorites = bool(helper_id) and self._effective_share_favorites(helper) and not typed_only
        approved = (helper_id,) if share_favorites else None
        service = self.programme_service
        registry = service.registry
        favorites = list(self.favorites_store.items)
        pools = [favorites, [h.station for h in self.history_store.items], list(self._all_stations),
                 list(self._remote_hits)]
        resolver = programme_ai.StationResolver(registry, pools)
        tz = local_zone()
        cancel = threading.Event()
        self._programme_cancel = cancel
        self._ask_ai_gen += 1
        gen = self._ask_ai_gen
        self._ask_cancelling = False
        view.set_error(None)
        view.set_running(True)
        if not helper_id:
            view.set_status(_("Reading the request…"))

        def progress(done: int, total: int) -> None:
            GLib.idle_add(lambda: (view.set_status(_("Loading programmes {0}/{1}…").format(done, total))
                                   if gen == self._ask_ai_gen else None, False)[1])

        def worker() -> tuple[programme_ai.ProgrammeAnswer, dict]:
            import datetime as _dt
            # favorites (names, nicknames, their stations and countries) only for the approved helper;
            # otherwise stations resolve through the public guide registry alone
            index, fav_keys, countries = programme_ai.ask_station_inputs(
                resolver, favorites, share_favorites=share_favorites)
            locale_countries = programme_ai.user_countries(())
            names = programme_ai.prompt_known_names(
                favorites,
                registry,
                locale_countries=locale_countries,
                include_favorites=share_favorites,
                typed_only=typed_only,
            )
            ctx = programme_ai.AskContext(
                now=_dt.datetime.now(tz), index=index,
                store=self.schedule_store, service=service, station_lookup=resolver.lookup,
                station_key_of=resolver.key_of, favorites_keys=fav_keys, countries=countries,
                known_names=names, language=current_language(),
                runner=self._ask_runner if helper_id else None, helper_id=helper_id or None,
                podcast_client=self.podcast_client,
                subscribed_shows=tuple(self.podcast_store.subscriptions),
                progress=progress, cancel=cancel,
                typed_only=typed_only, include_favorites=share_favorites,
                locale_countries=locale_countries,
                approved=approved)
            ans = programme_ai.run_programme_ask(prompt, ctx, interp=interp, pick_key=pick_key,
                                                 pick_entry=pick_entry)
            playable: dict[str, RadioStation | None] = {}
            for hit in (ans.search.hits if ans.search else []):
                if hit.station_key not in playable:
                    playable[hit.station_key] = resolver.lookup(hit.station_key)
            return ans, playable

        def done(result: Any, error: BaseException | None) -> None:
            GLib.idle_add(self._on_programme_done, gen, prompt, result, error)

        self._ask_worker_thread = run_in_background(worker, done)

    def _on_programme_done(self, gen: int, prompt: str, result: Any, error: BaseException | None) -> bool:
        self._ask_worker_thread = None
        self._ask_cancelling = False
        view = self._ask_ai_view
        if view is not None and not self._ask_runner.busy:
            view.set_running(False)
        if gen != self._ask_ai_gen or view is None:
            return False
        if error is not None:
            msg = str(error).strip() or _("Ask AI request failed.")
            if msg.lower() != "cancelled":
                view.set_error(msg, show_settings_link=isinstance(error, AskError))
            return False
        ans, playable = result
        if getattr(ans, "not_approved", False) or ans.interp.ai_note == NOT_APPROVED_ERROR:
            self._revoke_favorites_consent()
        tz = local_zone()
        store = self.schedule_store

        def station_for(hit) -> RadioStation | None:
            return playable.get(hit.station_key)

        def guarded(func, *args, **kwargs):
            return run_guarded(self._show_toast, func, *args, **kwargs)

        def schedule_hit(hit):
            st = station_for(hit)
            if st is None:
                self._show_toast(_("This station is not in your favorites or the loaded list yet."), 3200)
                return None
            result = guarded(programme_ai.schedule_hit, store, st, hit, tz,
                             stop_at_end=bool(self.settings_store.get(STOP_AT_END_KEY)))
            if result is not None and result.mode != "existing":
                self._on_schedule_entry_saved(result.entry, True)
            return result

        def open_programme(hit):
            st = station_for(hit)
            if st is not None:
                self._open_programme_dialog(st)
            else:
                self._show_toast(_("This station is not in your favorites or the loaded list yet."), 3200)

        def play_hit(hit):
            st = station_for(hit)
            if st is not None:
                self._play_station(st)

        def schedule_manual(a):
            plan = a.plan
            self._open_schedule_editor(a.station, start_at=plan.first_fire if plan else None,
                                       duration_min=plan.duration_min if plan else 0)

        def confirm(a):
            # the only schedule write of a programme Ask: the user's Confirm click on the shown proposal
            if a.kind != "confirm" or a.applied:
                return None
            return guarded(programme_ai.confirm_answer, store, a)

        actions = ProgrammeCardActions(
            schedule_hit=schedule_hit,
            undo_hit=lambda result: bool(guarded(programme_ai.undo_hit_schedule, store, result)),
            open_programme=open_programme,
            play_hit=play_hit,
            can_play=lambda hit: station_for(hit) is not None,
            undo_answer=lambda a: guarded(programme_ai.undo_answer, store, a),
            edit_entry=lambda entry: self._open_schedule_editor(entry.station, entry=store.get(entry.id) or entry),
            open_schedule=lambda: self._set_schedule_open(True),
            pick_station=lambda a, key: self._on_programme_ask(a.question, interp=a.interp, pick_key=key),
            pick_entry=lambda a, eid: self._on_programme_ask(a.question, interp=a.interp, pick_entry=eid),
            schedule_manual=schedule_manual,
            confirm=confirm,
        )
        view.set_widget_answer(prompt, build_programme_card(ans, tz, actions))
        return False

    def _on_ask_ai_cancel(self) -> None:
        cancel = getattr(self, "_programme_cancel", None)
        if cancel is not None:
            cancel.set()
        self._ask_ai_gen += 1
        self._ask_runner.cancel()
        worker = self._ask_worker_thread
        if self._ask_runner.busy or (worker is not None and worker.is_alive()):
            # the worker (an AI call or a guide download) ends on its own soon; Ask comes back then
            self._ask_cancelling = True
            if self._ask_ai_view is not None:
                self._ask_ai_view.set_running(True, cancelling=True)
        else:
            self._ask_cancelling = False
            if self._ask_ai_view is not None:
                self._ask_ai_view.set_running(False)

    def _on_ask_ai_done(
        self,
        gen: int,
        prompt: str,
        result: Any,
        error: BaseException | None,
    ) -> bool:
        self._ask_worker_thread = None
        self._ask_cancelling = False
        if self._ask_ai_view is not None and not self._ask_runner.busy:
            self._ask_ai_view.set_running(False)
        if gen != self._ask_ai_gen:
            return False
        if self._ask_ai_view is None:
            return False
        if error is not None:
            msg = str(error).strip() or _("Ask AI request failed.")
            if msg.lower() == "cancelled":
                return False
            self._ask_ai_view.set_error(msg, show_settings_link=isinstance(error, AskError))
            return False
        if isinstance(result, tuple) and len(result) == 2:
            ans, stream_hits = result
            if isinstance(ans, RadioAiAnswer):
                self._ask_ai_view.set_answer(prompt, ans)
            self._ask_ai_view.set_streaming_results(list(stream_hits or []))
        elif isinstance(result, RadioAiAnswer):
            self._ask_ai_view.set_answer(prompt, result)
            self._ask_ai_view.set_streaming_results([])
        return False

    def _shutdown_ask_ai(self) -> None:
        """Cancel any active Ask, wait briefly for worker cleanup, then release loaded local models."""
        cancel = getattr(self, "_programme_cancel", None)
        if cancel is not None:
            cancel.set()
        self._ask_ai_gen += 1
        self._ask_runner.cancel()
        if self._ask_ai_view is not None:
            self._ask_ai_view.dispose_timers()
        worker = self._ask_worker_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.5)
        self._ask_worker_thread = None
        self._ask_cancelling = False
        if self._settings_page is not None:
            self._settings_page.shutdown()
        self._ask_runner.release()

    def _run_ai_topic_search(self, action: TopicSearchAction) -> None:
        self._select_view("topics")
        if self._topic_view is not None:
            self._topic_view.run_search(
                action.query,
                language=action.language,
                broadcaster=action.broadcaster,
                planned=action.planned,
            )

    def _apply_ai_station_filter(self, action: StationFilterAction) -> None:
        self._select_view(self._last_map_view_id or "atlas", animate=False)
        if not self._small_view and not self._is_map_hidden() and self._right_panel_mode != "stations":
            self._right_panel_mode = "stations"
            self.settings_store.set("drawer_open", True)
            self._apply_layout_mode()


        self._active_category = category_from_id(action.category).id
        self._hd_only = bool(action.hd_only)
        self._selected_cluster = None
        for cid, btn in self._cat_buttons.items():
            if cid == self._active_category:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._sync_quality_drawers()
        if self._search_entry is not None:
            if self._search_entry.get_text() != action.query:
                self._search_entry.set_text(action.query)
            else:
                self._search_query = action.query
                self._apply_filters()
        else:
            self._search_query = action.query
            self._apply_filters()
        self._show_toast(_("Applied filter: {0}").format(action.label[:48]))

    # --- Scheduled starts ---

    def _station_menu_actions(self) -> StationMenuActions:
        return StationMenuActions(
            play=self._play_and_focus_station,
            focus=self._focus_station,
            show_programme=self._open_programme_dialog,
            schedule_start=lambda st: self._open_schedule_editor(st),
            open_website=self._open_station_website,
            copy_stream_url=self._copy_stream_url,
            toggle_favorite=self._toggle_favorite,
            is_favorite=self.favorites_store.is_favorite,
            favorite_position=self._favorite_position,
            move_favorite=self._move_favorite,
            rename_favorite=self._rename_favorite,
            set_favorite_group=self._set_favorite_group,
            remove_favorite=self._remove_favorite,
        )

    def _favorite_position(self, uuid: str) -> tuple[int, int] | None:
        items = self.favorites_store.items
        idx = next((i for i, s in enumerate(items) if s.uuid == uuid), -1)
        return (idx, len(items)) if idx >= 0 else None

    def _open_programme_dialog(self, station: RadioStation) -> None:
        if self._window is None:
            return
        if not self._window_visible:
            self._show_window()
        dlg = ProgrammeDialog(
            parent=None if self._overlay_mode else self._window,
            station=station,
            on_schedule_start=lambda st: self._open_schedule_editor(st),
            on_open_website=self._open_station_website,
            on_open_schedule=lambda: self._set_schedule_open(True),
            service=self.programme_service,
            store=self.schedule_store,
            settings=self.settings_store,
            tz=local_zone(),
            on_scheduled=lambda entry: self._on_schedule_entry_saved(entry, True),
        )
        self._yield_overlay_for_dialog(dlg)
        dlg.present()

    @property
    def programme_service(self) -> ProgrammeService:
        """The programme guide (registry + cache), created on first use; fetches only on user action."""
        svc = getattr(self, "_programme_service", None)
        if svc is None:
            svc = ProgrammeService(lang=current_language())
            self._programme_service = svc
        svc.lang = current_language()
        return svc

    def _open_schedule_editor(self, station: RadioStation | None, *, entry: ScheduleEntry | None = None,
                              start_at: int | None = None, duration_min: int = 0) -> None:
        if self._window is None:
            return
        if not self._window_visible:
            self._show_window()
        dlg = ScheduleEditor(
            parent=None if self._overlay_mode else self._window,
            store=self.schedule_store,
            tz=local_zone(),
            station=station,
            entry=entry,
            search_stations=self._schedule_station_candidates,
            on_saved=self._on_schedule_entry_saved,
            start_at=start_at,
            duration_min=duration_min,
        )
        self._yield_overlay_for_dialog(dlg)
        dlg.present()

    def _on_schedule_entry_saved(self, entry: ScheduleEntry, _created: bool) -> None:
        if entry.next_fire_epoch > 0:
            self._show_toast(
                _("Scheduled: {0} · {1}").format(entry.station.display_name, format_short_when(entry.next_fire_epoch)),
                3200,
            )

    def _schedule_station_candidates(self, query: str) -> list[RadioStation]:
        """Station picker: favorites + recent first, then the loaded directory and search hits."""
        tokens = [t for t in normalize_search_text(query or "").split() if t]
        out: list[RadioStation] = []
        seen: set[str] = set()
        recent = [h.station for h in self.history_store.items]
        pools: list[list[RadioStation]] = [self.favorites_store.items, recent]
        if tokens:
            pools += [self._remote_hits, self._all_stations]
        for pool in pools:
            for st in pool:
                if st.uuid in seen or st.is_on_demand or not is_safe_stream_url(st.stream_url):
                    continue
                if tokens and not all(tok in st.search_index for tok in tokens):
                    continue
                seen.add(st.uuid)
                out.append(st)
                if len(out) >= (30 if tokens else 12):
                    return out
        return out

    def _delete_schedule_entry(self, entry: ScheduleEntry) -> None:
        try:
            token = self.schedule_store.delete_entry(entry.id)
        except (TimeoutError, OSError, ScheduleError):
            self._show_toast(_("Could not save the schedule. Please try again."))
            return
        self._sched_undo = token
        if token is not None and self._schedule_page is not None:
            self._schedule_page.show_undo(_("Deleted {0}").format(entry.station.display_name))

    def _undo_delete_schedule_entry(self) -> None:
        token, self._sched_undo = self._sched_undo, None
        try:
            self.schedule_store.restore(token)
        except (TimeoutError, OSError, ScheduleError):
            self._show_toast(_("Could not save the schedule. Please try again."))

    def _toggle_schedule_entry(self, entry: ScheduleEntry, enabled: bool) -> None:
        if entry.enabled == enabled:
            return
        try:
            self.schedule_store.set_enabled(entry.id, enabled)
        except ScheduleError:
            self._show_toast(_("This time has passed. Edit it to pick a new time."))
            GLib.idle_add(lambda: (self._refresh_schedule_ui(), False)[1])
        except (TimeoutError, OSError):
            self._show_toast(_("Could not save the schedule. Please try again."))

    def _set_schedules_paused(self, paused: bool) -> None:
        try:
            self.schedule_store.set_paused(paused)
        except (TimeoutError, OSError, ScheduleError):
            self._show_toast(_("Could not save the schedule. Please try again."))
            return
        self._show_toast(_("Scheduled starts paused") if paused else _("Scheduled starts resumed"))
        self._refresh_schedule_ui()

    @staticmethod
    def _schedule_signature(doc) -> tuple:
        return tuple(repr(e.to_dict()) for e in doc.entries) + (doc.paused,)

    def _refresh_schedule_ui(self) -> None:
        doc = self.schedule_store.load()
        self._last_schedule_sig = self._schedule_signature(doc)
        now = int(time.time())
        pending = pending_entries(doc, now)
        if self._clock_badge is not None:
            self._clock_badge.set_text(str(len(pending)) if len(pending) < 100 else "99+")
            self._clock_badge.set_visible(bool(pending))
        if self._clock_btn is not None:
            if pending:
                nxt = pending[0]
                self._clock_btn.set_tooltip_text(
                    _("Scheduled starts — next: {0} · {1}").format(
                        nxt.station.display_name, format_short_when(nxt.next_fire_epoch)
                    )
                )
            else:
                self._clock_btn.set_tooltip_text(
                    _("Scheduled starts (paused)") if doc.paused and doc.entries else _("Scheduled starts")
                )
        if self._schedule_page is not None and self._page == "schedule":
            self._schedule_page.set_entries(doc.entries, paused=doc.paused, now=now, tz=local_zone())
        self._refresh_widget_view()

    def _on_schedules_changed(self) -> bool:
        """After every save (ours or the dispatcher's) and on a file change from elsewhere."""
        self._refresh_schedule_ui()
        self._request_timer_sync()
        self._arm_exact_schedule_check()
        return False

    # In-process check: every 15 s, on file change and at the exact start time of a start due soon.

    def _start_schedule_watch(self) -> None:
        if self._sched_tick_id == 0:
            self._sched_tick_id = GLib.timeout_add_seconds(SCHEDULE_TICK_SEC, self._on_schedule_tick)
        try:
            gfile = Gio.File.new_for_path(str(self.schedule_store.path))
            self._sched_monitor = gfile.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
            self._sched_monitor.connect("changed", self._on_schedule_file_event)
        except GLib.Error:
            self._sched_monitor = None
        self._request_timer_sync()
        self._arm_exact_schedule_check()

    def _stop_schedule_watch(self) -> None:
        for attr in ("_sched_tick_id", "_sched_exact_id", "_timer_sync_id", "_timer_retry_id"):
            sid = getattr(self, attr)
            if sid:
                GLib.source_remove(sid)
                setattr(self, attr, 0)
        if self._sched_monitor is not None:
            self._sched_monitor.cancel()
            self._sched_monitor = None
        if self._sched_watch is not None and self._sched_watch.get("retry_id"):
            GLib.source_remove(self._sched_watch["retry_id"])
        self._sched_watch = None

    def _on_schedule_file_event(self, _mon, _file, _other, _event) -> None:
        GLib.timeout_add(250, lambda: (self._on_schedule_file_settled(), False)[1])

    def _on_schedule_file_settled(self) -> None:
        if self._schedule_signature(self.schedule_store.load()) == self._last_schedule_sig:
            return
        self._on_schedules_changed()
        self._check_schedules_now()

    def _on_schedule_tick(self) -> bool:
        self._check_schedules_now()
        self._refresh_schedule_ui()
        return True

    def _arm_exact_schedule_check(self) -> None:
        if self._sched_exact_id:
            GLib.source_remove(self._sched_exact_id)
            self._sched_exact_id = 0
        earliest = self.schedule_store.earliest_fire()
        delay = earliest - time.time() if earliest > 0 else -1
        if 0 < delay <= SCHEDULE_TICK_SEC + 1:
            self._sched_exact_id = GLib.timeout_add(int(delay * 1000) + 50, self._on_exact_schedule_check)

    def _on_exact_schedule_check(self) -> bool:
        self._sched_exact_id = 0
        self._check_schedules_now()
        return False

    def _check_schedules_now(self) -> None:
        try:
            self.schedule_store.refresh_repeats()   # the time zone may have changed
        except (TimeoutError, OSError, ScheduleError):
            pass
        self._run_scheduled(cold=False, lookahead=0)
        self._arm_exact_schedule_check()

    def _run_scheduled(self, *, cold: bool, lookahead: int | None = None) -> None:
        """The --run-scheduled dispatcher (systemd service, request file) and the in-process check."""
        try:
            if lookahead is None:
                result = self.schedule_store.claim_due()
            else:
                result = self.schedule_store.claim_due(lookahead=lookahead)
        except (TimeoutError, OSError, ScheduleError):
            result = DispatchResult()
        if result.missed:
            first = result.missed[0]
            due = result.due_at.get(first.id, 0)
            msg = _("Missed scheduled start: {0} at {1}").format(
                first.station.display_name, format_time(due) if due else "?"
            )
            if len(result.missed) > 1:
                msg = f"{msg} (+{len(result.missed) - 1})"
            # a cold run that starts nothing quits at once: deliver the notification first
            self._notify_or_toast(msg, wait=cold and result.fire is None and not self._window_ever_shown)
        if result.fire is not None:
            self._fire_scheduled(result.fire, result.stop_at)
        if cold:
            # this process may quit at once: re-arm the timer before that (a failure is shown and
            # retried like any other; the quit path below retries once more and notifies)
            self._sync_timer_now()
            if result.fire is None and not self._window_ever_shown:
                GLib.idle_add(lambda: (self._quit_completely(), False)[1])

    def _fire_scheduled(self, entry: ScheduleEntry, stop_at: int) -> None:
        if entry.streaming_uri:
            self._cancel_quit_when_idle()
            self._cancel_scheduled_play()
            label = entry.streaming_title or entry.station.display_name
            uri = entry.streaming_uri
            prov = (entry.streaming_provider or "").strip().lower()
            entry_id = entry.id
            cold_run = bool(self._sched_cold and not self._window_ever_shown)
            if self._last_snapshot.is_active:
                self.player.stop()

            def _worker() -> str:
                return self._play_streaming_uri_outcome(uri, label, prov)

            def _done(outcome: Any, err: BaseException | None) -> None:
                def _ui() -> bool:
                    out = str(outcome or "failed") if err is None else "failed"
                    if out == "failed":
                        try:
                            self.schedule_store.mark_status(entry_id, "error")
                        except Exception:
                            pass
                        self._notify_or_toast(_("Scheduled start failed: {0}").format(label))
                        if cold_run and not self._window_ever_shown:
                            self._sync_timer_now()
                            self._quit_completely()
                        return False
                    self._notify_or_toast(_("Scheduled start: {0}").format(label))
                    remaining = stop_at - int(time.time()) if stop_at > 0 else 0
                    if out == "playing" and remaining > 0 and prov == "spotify" and self.spotify_client.is_connected():
                        self._arm_streaming_stop(remaining, cold_run=cold_run)
                    elif cold_run and not self._window_ever_shown:
                        self._sync_timer_now()
                        self._quit_completely()
                    return False

                GLib.idle_add(_ui)

            run_in_background(_worker, _done)
            return
        st = entry.station
        snap = self._last_snapshot
        self._cancel_quit_when_idle()
        if (
            not snap.is_on_demand
            and snap.station is not None
            and snap.station.uuid == st.uuid
            and snap.status in ("playing", "connecting", "buffering")
        ):
            # that station is already on: keep playing, but this start's stop time replaces an earlier one
            remaining = stop_at - int(time.time()) if stop_at > 0 else 0
            if remaining > 0:
                self._arm_scheduled_stop(remaining)
            elif self._sched_autostop:
                self._sched_autostop = False
                self._cancel_sleep_timer(restore_volume=True)
            return
        self._cancel_scheduled_play()
        self._play_station(st, scheduled=True)
        self._sched_watch = {"id": entry.id, "station": st, "attempts": 0, "retry_id": 0}
        if stop_at > 0:
            remaining = stop_at - int(time.time())
            if remaining > 0:
                self._arm_scheduled_stop(remaining)
        self._notify_or_toast(_("Scheduled start: {0}").format(st.display_name))

    def _arm_scheduled_stop(self, seconds: int) -> None:
        self._cancel_sleep_timer(restore_volume=True)
        self._sleep_remaining = max(1, int(seconds))
        if self._now_bar is not None:
            self._now_bar.set_sleep_remaining(self._sleep_remaining)
        self._sleep_timer_id = GLib.timeout_add_seconds(1, self._on_sleep_tick)
        self._sched_autostop = True

    def _cancel_streaming_stop(self) -> None:
        if self._streaming_stop_id:
            GLib.source_remove(self._streaming_stop_id)
            self._streaming_stop_id = 0
        self._streaming_stop_end_epoch = 0

    def _arm_streaming_stop(self, seconds: int, *, cold_run: bool = False) -> None:
        if hasattr(self, "_cancel_streaming_stop"):
            self._cancel_streaming_stop()
        secs = max(1, int(seconds))
        self._streaming_stop_end_epoch = int(time.time()) + secs

        def _stop_spotify() -> bool:
            self._streaming_stop_id = 0
            self._streaming_stop_end_epoch = 0
            run_in_background(
                lambda: self.spotify_client.pause(),
                lambda _r, _e: GLib.idle_add(
                    lambda: (
                        self._quit_completely() if (cold_run and not self._window_ever_shown) else None,
                        False,
                    )[1]
                ),
            )
            return False

        self._streaming_stop_id = GLib.timeout_add_seconds(secs, _stop_spotify)

    def _cancel_scheduled_play(self) -> None:
        """The user picked, paused or stopped something: a schedule's retries and auto-stop end."""
        watch, self._sched_watch = self._sched_watch, None
        if watch is not None and watch.get("retry_id"):
            GLib.source_remove(watch["retry_id"])
        if hasattr(self, "_cancel_streaming_stop"):
            self._cancel_streaming_stop()
        if self._sched_autostop:
            self._sched_autostop = False
            self._cancel_sleep_timer(restore_volume=True)

    def _watch_scheduled_snapshot(self, snap: PlaybackSnapshot) -> None:
        watch = self._sched_watch
        if watch is None or watch.get("retry_id"):
            return
        st = snap.station
        if snap.is_on_demand or st is None or st.uuid != watch["station"].uuid:
            return
        if snap.status == "playing":
            self._sched_watch = None
        elif snap.status == "error":
            if watch["attempts"] < SCHEDULED_RETRIES:
                watch["attempts"] += 1
                watch["retry_id"] = GLib.timeout_add_seconds(SCHEDULED_RETRY_SEC, self._retry_scheduled, watch)
            else:
                self._sched_watch = None
                self._scheduled_failed(watch)

    def _retry_scheduled(self, watch: dict[str, Any]) -> bool:
        watch["retry_id"] = 0
        if self._sched_watch is watch:
            self._play_station(watch["station"], scheduled=True)
        return False

    def _scheduled_failed(self, watch: dict[str, Any]) -> None:
        try:
            self.schedule_store.mark_status(watch["id"], "error")
        except (TimeoutError, OSError, ScheduleError):
            pass
        if self._sched_autostop:
            self._sched_autostop = False
            self._cancel_sleep_timer(restore_volume=True)
        self._notify_or_toast(_("Scheduled start failed: {0}").format(watch["station"].display_name))
        if self._sched_cold and not self._window_ever_shown:
            self._quit_when_idle(1500)

    def _quit_when_idle(self, delay_ms: int) -> None:
        """Quit a hidden schedule-only process after ``delay_ms`` unless by then the window was shown, a station
        plays or another scheduled start is being watched (a back-to-back start fired in between)."""
        if self._sched_quit_id:
            GLib.source_remove(self._sched_quit_id)

        def check() -> bool:
            self._sched_quit_id = 0
            snap = self._last_snapshot
            busy = snap.status in ("playing", "connecting", "buffering") or self._sched_watch is not None
            if self._sched_cold and not self._window_ever_shown and not busy:
                self._quit_completely()
            return False

        self._sched_quit_id = GLib.timeout_add(delay_ms, check)

    def _cancel_quit_when_idle(self) -> None:
        if self._sched_quit_id:
            GLib.source_remove(self._sched_quit_id)
            self._sched_quit_id = 0

    def _notify_or_toast(self, message: str, *, wait: bool = False) -> None:
        """A toast while the window is shown, else one desktop notification (the window is never raised).
        ``wait``: deliver it before returning (the process is about to quit)."""
        if self._window_visible:
            self._show_toast(message, 3500)
        else:
            notify.send(message, background=not wait)

    # systemd user timer (static service + the earliest start), off the GTK thread

    def _request_timer_sync(self) -> None:
        if not self._timer_sync.enabled:
            return
        if self._timer_sync_id:
            GLib.source_remove(self._timer_sync_id)
        self._timer_sync_id = GLib.timeout_add(400, self._start_timer_sync)

    def _start_timer_sync(self) -> bool:
        self._timer_sync_id = 0
        if self._timer_sync_busy:
            self._timer_sync_again = True
            return False
        self._timer_sync_busy = True

        def worker() -> None:
            try:
                result = self._timer_sync.sync(self.schedule_store.earliest_fire())
            except Exception:
                result = "failed"            # never taken for armed
            GLib.idle_add(self._timer_sync_done, result)

        threading.Thread(target=worker, daemon=True).start()
        return False

    def _timer_sync_done(self, result: str = "") -> bool:
        self._timer_sync_busy = False
        self._set_timer_result(result)
        if self._timer_sync_again:
            self._timer_sync_again = False
            self._request_timer_sync()
        return False

    def _set_timer_result(self, result: str) -> None:
        """A timer that could not be armed is shown on the schedule page and tried again every
        TIMER_RETRY_SEC (TimerSync re-activates it: matching files alone never count as armed)."""
        self._timer_failed = timer_not_armed(result)
        if self._schedule_page is not None:
            self._schedule_page.set_timer_failed(self._timer_failed)
        if self._timer_failed and not self._timer_retry_id:
            def retry() -> bool:
                self._timer_retry_id = 0
                self._request_timer_sync()
                return False
            self._timer_retry_id = GLib.timeout_add_seconds(TIMER_RETRY_SEC, retry)

    def _flush_timer_sync(self) -> None:
        """On quit: a debounced, queued or failed (retry pending) timer sync runs now (a running one
        finishes first: TimerSync locks), so a start saved just before quitting still wakes the app and
        a deleted one does not; a timer that still cannot be armed is told in one notification."""
        pending = (bool(self._timer_sync_id) or self._timer_sync_busy or self._timer_sync_again
                   or self._timer_failed or bool(self._timer_retry_id))
        for attr in ("_timer_sync_id", "_timer_retry_id"):
            sid = getattr(self, attr)
            if sid:
                GLib.source_remove(sid)
                setattr(self, attr, 0)
        self._timer_sync_again = False
        if pending:
            self._sync_timer_now(quitting=True)

    def _sync_timer_now(self, *, quitting: bool = False) -> None:
        """One timer sync on this thread. Not quitting: its result is shown and a failure retried
        (_set_timer_result). Quitting: a timer that is not armed while starts are pending gets one
        desktop notification, since nothing will start the closed app."""
        if not self._timer_sync.enabled:
            return
        try:
            result = self._timer_sync.sync(self.schedule_store.earliest_fire())
        except Exception:
            result = "failed"
        if not quitting:
            self._set_timer_result(result)
        elif timer_not_armed(result) and self.schedule_store.earliest_fire() > 0:
            notify.send(_(TIMER_FAILED_QUIT_TEXT), background=False)

    # --- Settings & Theme ---

    def _set_page(self, page: str) -> None:
        """explore, settings or schedule (side pages close with Esc / Backspace)."""
        next_page = page if page in ("settings", "schedule") else "explore"
        if next_page != "explore":
            if self._widget_view:
                if self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                    self._relaunch_for_view_mode("full", extra_args=["--page", next_page])
                    return
                self._save_window_geometry()
                self._return_to_widget_after_overlay = True
                self._widget_view = False
            if self._small_view:
                if self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                    self._relaunch_for_view_mode("full", extra_args=["--page", next_page])
                    return
                self._small_view = False
        elif self._page != "explore" and self._return_to_widget_after_overlay:
            self._widget_view = True
            self._return_to_widget_after_overlay = False
            if self._window is not None:
                ws = self.settings_store.get("widget_size", [380, 520])
                if isinstance(ws, list) and len(ws) == 2:
                    self._window.set_default_size(max(300, int(ws[0])), max(110, int(ws[1])))
        self._page = next_page
        self._settings_open = self._page != "explore"
        if self._page == "settings":
            self._refresh_ai_helpers_async()
        elif self._page == "schedule":
            self._refresh_schedule_ui()
        self._apply_layout_mode()


    def _set_settings_open(self, opened: bool) -> None:
        self._set_page("settings" if opened else "explore")
        self._sync_effective_theme()

    def _set_schedule_open(self, opened: bool) -> None:
        self._set_page("schedule" if opened else "explore")
        self._sync_effective_theme()

    def _on_setting_changed(self, key: str, value: Any) -> None:
        if key == "ai_share_favorites":
            consent = self._helper_consent_key(self._active_ai_helper()) if value is True else ""
            if consent:
                self.settings_store.update({"ai_share_favorites": True, "ai_share_favorites_helper": consent})
            else:
                self.settings_store.update({"ai_share_favorites": False, "ai_share_favorites_helper": ""})
        else:
            self.settings_store.set(key, value)
        if key == "ai_helper" and not self._ai_helpers_loading:
            self._reconcile_favorites_consent()
        if key == "language":
            set_language(value)
            # Re-exec cleanly onto the settings page so every label updates immediately
            self._reexec_for_language()
        elif key == "appearance":
            self.theme.set_appearance(str(value))
        elif key == "app_skin":
            self._sync_effective_theme()
        elif key == "corners":
            self._sync_effective_theme()
        elif key in ("widget_skin", "widget_corners"):
            self._sync_effective_theme()
        elif key == "skin":
            self._apply_skin_to_views()
        elif key == "show_borders":
            if self._osm_map is not None:
                self._osm_map.set_show_borders(bool(value))
            self._refresh_toggle_buttons()
        elif key == "auto_rotate":
            if self._globe is not None:
                self._globe.set_auto_rotate(bool(value))
            self._refresh_toggle_buttons()
        elif key == "day_night":
            if self._globe is not None:
                self._globe.set_day_night(bool(value))
            self._refresh_toggle_buttons()
        elif key == "hide_map":
            self._apply_layout_mode()

        elif key == "start_small_view":
            if value is True:
                self.settings_store.set("default_view", "small")
            elif str(self.settings_store.get("default_view", "full")) == "small":
                self.settings_store.set("default_view", "full")
            self._refresh_toggle_buttons()
        elif key == "default_view":
            self.settings_store.set("start_small_view", str(value) == "small")
            self._refresh_toggle_buttons()
        elif key == "mpris_bridge":
            if not bool(value):
                self._streaming_now = None
                if self._streaming_view is not None:
                    self._streaming_view.set_active_playback(None)
                if self._widget_view_ctrl is not None:
                    self._widget_view_ctrl.set_streaming_state(
                        streaming_now=None,
                        streaming_favorites=self.streaming_favorites_store.items,
                    )
            self._sync_mpris_polling()
        elif key == "widget_animations":
            if self._widget_view_ctrl is not None:
                self._widget_view_ctrl.set_animations_enabled(bool(value))
        elif key == "widget_background":
            if self._widget_view_ctrl is not None:
                self._widget_view_ctrl.set_background_style(str(value))
        elif key == "widget_background_color":
            if self._widget_view_ctrl is not None:
                self._widget_view_ctrl.set_background_color(str(value))
        elif key in ("ai_enabled", "ai_helper", "ai_token_hint", "ai_share_favorites", "ai_typed_only"):
            if key == "ai_token_hint" and value is True and self._ask_ai_view is not None:
                self._ask_ai_view.reset_session_token_hint()
            self._sync_ai_ui()
            self._sync_ai_context()

    def _reexec_for_language(self) -> None:
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        self._save_window_geometry()
        if self._cols_save_id:
            GLib.source_remove(self._cols_save_id)
            self._save_column_widths()
        was_active = self._last_snapshot.is_active
        self._shutdown_ask_ai()
        if self.mpris is not None:
            self.mpris.dispose()
        self.player.dispose()
        self.tile_fetcher.shutdown()
        argv = [sys.executable, sys.argv[0], "--page", "settings"]
        if was_active:
            argv.append("--resume")
        os.execv(sys.executable, argv)

    def _on_theme_poll(self) -> bool:
        self.theme.poll_reload()
        return True

    def _on_theme_changed(self) -> None:
        self._apply_skin_to_views()

    def _on_tile_ready_bg(self, skin_id: str, layer: str, z: int, x: int, y: int, data: bytes) -> None:
        if self._osm_map is not None:
            self._osm_map.on_tile_downloaded(skin_id, layer, z, x, y, data)

    # --- Keyboard Shortcuts ---

    def _entry_has_focus(self) -> bool:
        if self._window is None:
            return False
        focus = self._window.get_focus()
        if focus is None:
            return False
        if isinstance(focus, (Gtk.Editable, Gtk.Text, Gtk.Entry, Gtk.SearchEntry, Gtk.TextView)):
            return True
        if self._widget_view and self._widget_view_ctrl is not None and self._widget_view_ctrl.is_search_focused():
            return True
        if self._favorites_panel is not None and self._favorites_panel.has_search_focus():
            return True
        if self._topic_view is not None and self._topic_view.has_search_focus():
            return True
        if self._ask_ai_view is not None and self._ask_ai_view.has_input_focus():
            return True
        return False

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)

        if ctrl and keyval in (Gdk.KEY_q, Gdk.KEY_Q):
            self._quit_completely()
            return True

        # Ctrl+F focuses the active workspace's search field
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            if self._widget_view and self._widget_view_ctrl is not None:
                self._widget_view_ctrl.focus_search()
                return True
            if self._settings_open:
                self._set_settings_open(False)
            if self._small_view:
                if self._small_tab != "stations":
                    self._set_small_tab("stations")
                if self._search_entry is not None:
                    self._search_entry.grab_focus()
                return True
            if self._active_view_id == "library" and self._favorites_panel is not None:
                self._favorites_panel.focus_search()
                return True
            if self._active_view_id == "topics" and self._topic_view is not None:
                self._topic_view.focus_search()
                return True
            if self._active_view_id == "ask_ai" and self._ask_ai_view is not None:
                self._ask_ai_view.focus_prompt()
                return True
            if self._search_entry is not None:
                self._search_entry.grab_focus()
                return True

        # Ctrl+1 Explore, Ctrl+2 Library, Ctrl+3 Topics, Ctrl+4 Schedule, Ctrl+0 Ask AI
        if ctrl and keyval == Gdk.KEY_1:
            if self._small_view and self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                self._relaunch_for_view_mode("full")
                return True
            self._small_view = False
            self._open_explore()
            return True
        if ctrl and keyval == Gdk.KEY_2:
            if self._small_view and self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                self._relaunch_for_view_mode("full", extra_args=["--tab", "library"])
                return True
            self._small_view = False
            self._select_view("library")
            return True
        if ctrl and keyval == Gdk.KEY_3:
            if self._small_view and self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                self._relaunch_for_view_mode("full", extra_args=["--tab", "topics"])
                return True
            self._small_view = False
            self._select_view("topics")
            return True
        if ctrl and keyval == Gdk.KEY_4:
            if self._small_view and self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                self._relaunch_for_view_mode("full", extra_args=["--page", "schedule"])
                return True
            self._small_view = False
            self._set_schedule_open(True)
            return True
        if ctrl and keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            if self._ai_enabled_effective():
                if self._small_view and self._app_id == WIDGET_APP_ID and self._can_relaunch_view_mode():
                    self._relaunch_for_view_mode("full", extra_args=["--tab", "ask_ai"])
                    return True
                self._small_view = False
                self._select_view("ask_ai")
                return True

        if keyval == Gdk.KEY_F12 and bool(self.settings_store.get("screenshots", True)):
            def _snap() -> None:
                saved = screenshots.capture_active_window()
                if saved:
                    GLib.idle_add(self._show_toast, _("Screenshot saved"))
            threading.Thread(target=_snap, daemon=True).start()
            return True

        if keyval == Gdk.KEY_Escape:
            # Unwind cleanly: input -> settings/schedule -> preview card -> right panel -> cluster -> search -> hide
            if self._widget_view and self._widget_view_ctrl is not None:
                if self._widget_view_ctrl.is_search_focused():
                    if self._window is not None:
                        self._window.set_focus(None)
                    return True
                if self._widget_view_ctrl.get_search_query().strip():
                    self._widget_view_ctrl.clear_search()
                    return True
                self._hide_window()
                return True
            if self._favorites_panel is not None and self._favorites_panel.clear_search_or_unfocus():
                return True
            if self._topic_view is not None and self._topic_view.clear_search_or_unfocus():
                return True
            if self._ask_ai_view is not None and self._ask_ai_view.clear_input_or_unfocus():
                return True
            if self._entry_has_focus():
                if self._search_entry is not None and self._search_query:
                    self._search_entry.set_text("")
                if self._window is not None:
                    self._window.set_focus(None)
                return True
            if self._settings_open:
                self._set_page("explore")
                return True
            if self._preview_station is not None:
                self._dismiss_preview_card()
                return True
            if (
                self._right_panel_mode
                and not self._small_view
                and self._right_stack is not None
                and self._right_stack.get_visible()
            ):
                self._set_right_panel("")
                return True
            if self._selected_cluster is not None:
                self._clear_cluster_selection()
                return True
            if self._search_query and self._search_entry is not None:
                self._search_entry.set_text("")
                return True
            self._hide_window()
            return True

        if self._entry_has_focus():
            return False

        if keyval == Gdk.KEY_BackSpace and self._settings_open:
            self._set_page("explore")
            return True

        if keyval == Gdk.KEY_slash:
            if self._widget_view and self._widget_view_ctrl is not None:
                self._widget_view_ctrl.focus_search()
                return True
            if self._settings_open:
                self._set_page("explore")
            if self._small_view:
                if self._small_tab != "stations":
                    self._set_small_tab("stations")
                if self._search_entry is not None:
                    self._search_entry.grab_focus()
                return True
            if self._active_view_id == "library" and self._favorites_panel is not None:
                self._favorites_panel.focus_search()
                return True
            if self._active_view_id == "topics" and self._topic_view is not None:
                self._topic_view.focus_search()
                return True
            if self._active_view_id == "ask_ai" and self._ask_ai_view is not None:
                self._ask_ai_view.focus_prompt()
                return True
            if self._search_entry is not None:
                self._search_entry.grab_focus()
                return True

        if keyval == Gdk.KEY_question and self._shortcuts_btn is not None:
            pop = self._shortcuts_btn.get_popover()
            if pop is not None:
                if pop.get_visible():
                    pop.popdown()
                else:
                    pop.popup()
                return True

        if self._settings_open:
            return False

        if keyval == Gdk.KEY_space:
            if self._widget_view:
                self._widget_toggle_play_pause()
            else:
                self._toggle_play_pause()
            return True

        if keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self._stop_playback()
            return True

        if keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self._toggle_mute()
            return True

        if keyval in (Gdk.KEY_r, Gdk.KEY_R):
            self._surprise_me()
            return True

        if keyval in (Gdk.KEY_x, Gdk.KEY_X):
            self._toggle_scan_mode()
            return True

        if keyval in (Gdk.KEY_t, Gdk.KEY_T):
            if self._now_bar is not None:
                self._now_bar.open_sleep_popover()
            return True

        if keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self._toggle_active_favorite()
            return True

        if keyval in (Gdk.KEY_c, Gdk.KEY_C):
            self._copy_active_track()
            return True

        if keyval in (Gdk.KEY_b, Gdk.KEY_B):
            if not self._is_non_geo_view() and not self._is_map_hidden() and not view_from_id(self._active_view_id).is_globe:
                self._toggle_borders()
                return True

        if keyval in (Gdk.KEY_0, Gdk.KEY_KP_0, Gdk.KEY_Home):
            if not self._is_non_geo_view() and not self._is_map_hidden():
                self._reset_current_view()
                return True

        if keyval in (Gdk.KEY_bracketleft, Gdk.KEY_p, Gdk.KEY_P) or (alt and keyval == Gdk.KEY_Left):
            self._step_station(-1)
            return True

        if keyval in (Gdk.KEY_bracketright, Gdk.KEY_n, Gdk.KEY_N) or (alt and keyval == Gdk.KEY_Right):
            self._step_station(1)
            return True

        # 1..9 (top row and numpad) quick-play favorites
        slot_num = 0
        if Gdk.KEY_1 <= keyval <= Gdk.KEY_9:
            slot_num = keyval - Gdk.KEY_0
        elif Gdk.KEY_KP_1 <= keyval <= Gdk.KEY_KP_9:
            slot_num = keyval - Gdk.KEY_KP_0
        if 1 <= slot_num <= 9:
            slot_st = self.favorites_store.slot(slot_num)
            if slot_st is not None:
                self._play_and_focus_station(slot_st)
                return True

        if self._widget_view:
            if keyval == Gdk.KEY_Left:
                if self._last_snapshot.is_on_demand:
                    self._seek_relative(-15.0)
                else:
                    self._step_station(-1)
                return True
            if keyval == Gdk.KEY_Right:
                if self._last_snapshot.is_on_demand:
                    self._seek_relative(30.0)
                else:
                    self._step_station(1)
                return True
            if keyval == Gdk.KEY_Up:
                if self._last_snapshot.muted:
                    self._toggle_mute()
                self._on_volume_changed(min(100, int(self._last_snapshot.volume) + 5))
                return True
            if keyval == Gdk.KEY_Down:
                self._on_volume_changed(max(0, int(self._last_snapshot.volume) - 5))
                return True
            return False

        if self._is_non_geo_view() or self._is_map_hidden():
            if self._last_snapshot.is_on_demand:
                if keyval == Gdk.KEY_Left:
                    self._seek_relative(-15.0)
                    return True
                if keyval == Gdk.KEY_Right:
                    self._seek_relative(15.0)
                    return True
            return False

        if keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self._zoom_in()
            return True
        if keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._zoom_out()
            return True

        view = view_from_id(self._active_view_id)
        if keyval == Gdk.KEY_Left:
            if view.is_globe and self._globe:
                self._globe.nudge(0.0, -14.0)
            elif self._osm_map:
                self._osm_map.nudge(90.0, 0.0)
            return True
        if keyval == Gdk.KEY_Right:
            if view.is_globe and self._globe:
                self._globe.nudge(0.0, 14.0)
            elif self._osm_map:
                self._osm_map.nudge(-90.0, 0.0)
            return True
        if keyval == Gdk.KEY_Up:
            if view.is_globe and self._globe:
                self._globe.nudge(12.0, 0.0)
            elif self._osm_map:
                self._osm_map.nudge(0.0, 90.0)
            return True
        if keyval == Gdk.KEY_Down:
            if view.is_globe and self._globe:
                self._globe.nudge(-12.0, 0.0)
            elif self._osm_map:
                self._osm_map.nudge(0.0, -90.0)
            return True
        return False

    # --- Music Streaming Services & MPRIS Bridge ---

    def _open_music_settings(self) -> None:
        self._set_settings_open(True)
        if self._settings_page is not None:
            self._settings_page.select_category("music")

    def _on_spotify_connect(self, client_id: str) -> None:
        cid = str(client_id or "").strip()
        if not cid:
            self._show_toast(_("Enter a Spotify Client ID first."), 3000)
            return
        self._show_toast(_("Opening browser for Spotify PKCE login…"), 4000)

        def worker() -> None:
            self.spotify_client.authorize_pkce(cid)

        def done(_res: Any, err: BaseException | None) -> None:
            def _ui() -> bool:
                if err is not None:
                    self._show_toast(_("Spotify connection failed."), 3500)
                else:
                    self._show_toast(_("Spotify connected."), 3000)
                if self._settings_page is not None:
                    self._settings_page.refresh_streaming_status(
                        spotify_connected=self.spotify_client.is_connected(),
                        spotify_client_id=cid,
                    )
                if self._streaming_view is not None:
                    self._streaming_view.refresh_all()
                return False

            GLib.idle_add(_ui)

        run_in_background(worker, done)

    def _on_spotify_disconnect(self) -> None:
        self.spotify_client.invalidate_pending_auth()
        if not self.streaming_auth_store.clear_spotify():
            self._show_toast(_("Could not disconnect Spotify."), 3000)
            return
        if self._streaming_now and self._streaming_now.get("bus_name") == "spotify_connect":
            self._streaming_now = None
        if self._settings_page is not None:
            self._settings_page.refresh_streaming_status(spotify_connected=False)
        if self._streaming_view is not None:
            self._streaming_view.refresh_all()
        self._sync_mpris_polling()
        self._show_toast(_("Spotify disconnected."), 2500)

    def _on_apple_tokens_saved(self, developer_token: str, user_token: str) -> None:
        if not self.streaming_auth_store.set_apple_music(
            developer_token=developer_token,
            user_token=user_token,
        ):
            self._show_toast(_("Could not save Apple Music tokens."), 3000)
            return
        if self._settings_page is not None:
            self._settings_page.refresh_streaming_status(
                spotify_connected=self.spotify_client.is_connected(),
                apple_configured=self.apple_music_client.is_configured(),
            )
        if self._streaming_view is not None:
            self._streaming_view.refresh_all()
        self._show_toast(_("Apple Music tokens saved."), 2500)

    def _resolve_and_open_apple_podcast_url(self, raw_url: str) -> None:
        self._podcast_feed_gen += 1
        gen = self._podcast_feed_gen
        self._loading_podcast_id = None
        self._podcast_feed_loading = True
        self._podcast_feed_error = None
        self._refresh_widget_view()

        def worker() -> None:
            try:
                resolved = self.podcast_client.resolve_apple_podcast_url(raw_url)
                if resolved.show is None:
                    GLib.idle_add(self._on_apple_podcast_failed, gen, resolved.error or _("This Apple Podcast does not publish a public RSS feed."))
                    return
                res = self.podcast_client.load_feed(resolved.show.feed_url, fallback_show=resolved.show, force_refresh=True)
                GLib.idle_add(self._on_apple_podcast_resolved, gen, resolved.show, res)
            except Exception:
                GLib.idle_add(self._on_apple_podcast_failed, gen, _("Could not resolve this Apple Podcasts link."))

        threading.Thread(target=worker, name="apple-podcast-resolve", daemon=True).start()

    def _on_apple_podcast_resolved(self, gen: int, show: PodcastShow, res) -> bool:
        if gen != self._podcast_feed_gen:
            return False
        if not self.podcast_store.is_subscribed(show.id):
            self.podcast_store.subscribe(res.show)
        existing = [s for s in self._podcast_results if s.id != res.show.id]
        self._podcast_results = [res.show] + existing
        self._show_toast(_('Added "{0}"').format(res.show.title), 3000)
        return self._on_podcast_feed_loaded(gen, res.show, res, None, False)

    def _on_apple_podcast_failed(self, gen: int, message: str) -> bool:
        if gen != self._podcast_feed_gen:
            return False
        self._podcast_feed_loading = False
        self._podcast_feed_error = message
        self._show_toast(message, 4000)
        self._refresh_widget_view()
        return False

    def _refresh_playlists_ui(self) -> None:
        pls = self.playlists_store.playlists
        if self._favorites_panel is not None and hasattr(self._favorites_panel, "set_playlists"):
            self._favorites_panel.set_playlists(pls, self._active_playlist_id, self._active_playlist_entry_id)
        if self._widget_view_ctrl is not None and hasattr(self._widget_view_ctrl, "set_playlists"):
            self._widget_view_ctrl.set_playlists(pls, self._active_playlist_id)

    def _play_playlist(self, playlist_id: str, start_index: int = 0) -> None:
        pl = self.playlists_store.by_id(playlist_id)
        if pl is None or not pl.items:
            return
        idx = max(0, min(len(pl.items) - 1, start_index))
        self._play_playlist_entry(playlist_id, pl.items[idx].id)

    def _play_playlist_entry(self, playlist_id: str, entry_id: str) -> None:
        pl = self.playlists_store.by_id(playlist_id)
        if pl is None:
            return
        entry = next((e for e in pl.items if e.id == entry_id), None)
        if entry is None:
            return
        self._active_playlist_id = playlist_id
        self._active_playlist_entry_id = entry.id
        self._refresh_playlists_ui()
        if entry.kind == "podcast_episode" and entry.contribution is not None:
            self._play_contribution(entry.contribution)
        elif entry.kind == "streaming" and entry.streaming is not None:
            self._play_streaming_item(entry.streaming)

    def _play_next_in_playlist(self) -> None:
        if not self._active_playlist_id or not self._active_playlist_entry_id:
            return
        nxt = self.playlists_store.next_after(self._active_playlist_id, self._active_playlist_entry_id)
        if nxt is not None:
            self._play_playlist_entry(self._active_playlist_id, nxt.id)

    def _play_prev_in_playlist(self) -> None:
        if not self._active_playlist_id or not self._active_playlist_entry_id:
            return
        prev = self.playlists_store.previous_before(self._active_playlist_id, self._active_playlist_entry_id)
        if prev is not None:
            self._play_playlist_entry(self._active_playlist_id, prev.id)

    def _add_spotify_item_to_queue(self, item: StreamingItem) -> None:
        if item.provider != "spotify" or not self.spotify_client.is_connected():
            self._show_toast(_("Spotify is not connected."), 3000)
            return

        def worker() -> bool:
            return self.spotify_client.add_to_queue(item.uri)

        def done(ok: Any, _err: BaseException | None) -> None:
            msg = _("Added to Spotify queue.") if ok else _("Could not add to Spotify queue.")
            GLib.idle_add(lambda: (self._show_toast(msg, 2500), False)[1])

        run_in_background(worker, done)

    def _send_playlist_to_spotify_queue(self, playlist_id: str) -> None:
        pl = self.playlists_store.by_id(playlist_id)
        if pl is None or not self.spotify_client.is_connected():
            self._show_toast(_("Spotify is not connected."), 3000)
            return
        uris = [
            e.streaming.uri
            for e in pl.items
            if e.kind == "streaming"
            and e.streaming is not None
            and e.streaming.provider == "spotify"
            and (e.streaming.uri.startswith("spotify:track:") or e.streaming.uri.startswith("spotify:episode:"))
        ][:25]
        if not uris:
            self._show_toast(_("No Spotify tracks or episodes in this playlist."), 3000)
            return

        def worker() -> tuple[int, int, bool]:
            queued = 0
            for uri in uris:
                if not self.spotify_client.add_to_queue(uri):
                    return (queued, len(uris), True)
                queued += 1
            return (queued, len(uris), False)

        def done(res: Any, _err: BaseException | None) -> None:
            queued, total, failed = res if isinstance(res, tuple) else (0, len(uris), True)
            if failed:
                msg = _("Queued {0} of {1} items on Spotify.").format(queued, total)
            else:
                msg = _("Queued {0} items on Spotify.").format(queued)
            GLib.idle_add(lambda: (self._show_toast(msg, 3000), False)[1])

        run_in_background(worker, done)

    def _play_streaming_item(self, item: StreamingItem) -> None:
        if hasattr(self, "_cancel_streaming_stop"):
            self._cancel_streaming_stop()
        self._play_streaming_uri(item.uri, item.title, item.provider)

    def _play_streaming_uri_outcome(self, uri: str, title: str = "", provider: str = "") -> str:
        if not uri:
            return "failed"
        if self._last_snapshot.is_active:
            self.player.stop()
        prov = (provider or "").strip().lower()
        if prov == "spotify":
            return self.spotify_client.play_with_outcome(uri)
        if prov == "apple_music":
            return "opened_external" if self.apple_music_client.open_item(uri) else "failed"
        if prov == "amazon_music" or uri.startswith("https://music.amazon."):
            return "opened_external" if AmazonMusicHelper.open_url(uri) else "failed"
        if uri.startswith("https://"):
            return "opened_external" if self.apple_music_client.open_item(uri) else "failed"
        return "failed"

    def _play_streaming_uri_sync(self, uri: str, title: str = "", provider: str = "") -> bool:
        return self._play_streaming_uri_outcome(uri, title, provider) != "failed"

    def _play_streaming_uri(self, uri: str, title: str = "", provider: str = "") -> None:
        if not uri:
            return
        if self._last_snapshot.is_active:
            self.player.stop()
        prov = (provider or "").strip().lower()
        if prov == "spotify":
            def worker() -> bool:
                return self.spotify_client.play(uri)

            def done(ok: Any, _err: BaseException | None) -> None:
                if not ok:
                    GLib.idle_add(lambda: (self._show_toast(_("No active Spotify device found."), 3000), False)[1])
                else:
                    GLib.timeout_add(400, lambda: (self._poll_mpris_async(), False)[1])

            run_in_background(worker, done)
            return
        if prov == "apple_music":
            self.apple_music_client.open_item(uri)
            return
        if prov == "amazon_music":
            AmazonMusicHelper.open_url(uri)
            return
        if uri.startswith("https://music.amazon."):
            AmazonMusicHelper.open_url(uri)
        elif uri.startswith("https://"):
            self.apple_music_client.open_item(uri)

    def _toggle_streaming_favorite(self, item: StreamingItem) -> bool:
        now_fav = self.streaming_favorites_store.toggle(item)
        self._on_streaming_favorites_changed()
        return now_fav

    def _on_streaming_favorites_changed(self) -> None:
        if self._streaming_view is not None:
            self._streaming_view.rebuild()
        if self._widget_view_ctrl is not None:
            self._widget_view_ctrl.set_streaming_state(
                streaming_now=self._streaming_now,
                streaming_favorites=self.streaming_favorites_store.items,
            )

    def _schedule_streaming_item(self, item: StreamingItem) -> None:
        if self._window is None:
            return
        if not self._window_visible:
            self._show_window()
        st = streaming_placeholder_station(item)
        dlg = ScheduleEditor(
            parent=None if self._overlay_mode else self._window,
            store=self.schedule_store,
            tz=local_zone(),
            station=st,
            search_stations=self._schedule_station_candidates,
            on_saved=self._on_schedule_entry_saved,
            streaming_uri=item.uri,
            streaming_title=item.title,
            streaming_provider=item.provider,
        )
        self._yield_overlay_for_dialog(dlg)
        dlg.present()

    def _poll_mpris_async(self) -> None:
        mpris_on = bool(self.settings_store.get("mpris_bridge", True))
        sp_on = self.spotify_client.is_connected()
        if not mpris_on and not sp_on:
            self._streaming_now = None
            if self._streaming_view is not None:
                self._streaming_view.set_active_playback(None)
            if self._widget_view_ctrl is not None:
                self._widget_view_ctrl.set_streaming_state(
                    streaming_now=None,
                    streaming_favorites=self.streaming_favorites_store.items,
                )
            return

        def worker() -> dict[str, Any] | None:
            info = self.mpris_bridge.get_active() if mpris_on else None
            if info is None and sp_on:
                info = self.spotify_client.currently_playing()
            return info

        def done(info: Any, _err: BaseException | None) -> None:
            def _ui() -> bool:
                self._streaming_now = dict(info) if isinstance(info, dict) else None
                if self._streaming_view is not None:
                    self._streaming_view.set_active_playback(self._streaming_now)
                if self._widget_view_ctrl is not None:
                    self._widget_view_ctrl.set_streaming_state(
                        streaming_now=self._streaming_now,
                        streaming_favorites=self.streaming_favorites_store.items,
                    )
                return False

            GLib.idle_add(_ui)

        run_in_background(worker, done)

    def _mpris_play_pause(self) -> None:
        info = self._streaming_now or {}
        bus = str(info.get("bus_name") or "")
        if bus == "spotify_connect":
            playing = bool(info.get("playing"))
            run_in_background(
                lambda: self.spotify_client.pause() if playing else self.spotify_client.resume(),
                lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
            )
            return
        if not bool(self.settings_store.get("mpris_bridge", True)):
            return
        run_in_background(
            lambda: self.mpris_bridge.play_pause(bus_name=bus or None),
            lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
        )

    def _mpris_prev(self) -> None:
        info = self._streaming_now or {}
        bus = str(info.get("bus_name") or "")
        if bus == "spotify_connect":
            run_in_background(
                lambda: self.spotify_client.previous_track(),
                lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
            )
            return
        if not bool(self.settings_store.get("mpris_bridge", True)):
            return
        run_in_background(
            lambda: self.mpris_bridge.previous_track(bus_name=bus or None),
            lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
        )

    def _mpris_next(self) -> None:
        info = self._streaming_now or {}
        bus = str(info.get("bus_name") or "")
        if bus == "spotify_connect":
            run_in_background(
                lambda: self.spotify_client.next_track(),
                lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
            )
            return
        if not bool(self.settings_store.get("mpris_bridge", True)):
            return
        run_in_background(
            lambda: self.mpris_bridge.next_track(bus_name=bus or None),
            lambda _r, _e: GLib.timeout_add(250, lambda: (self._poll_mpris_async(), False)[1]),
        )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    app = EarthRadioApp(initial_args=args)
    return app.run([])
