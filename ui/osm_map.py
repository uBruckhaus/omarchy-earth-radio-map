"""GPU-accelerated interactive OpenStreetMap slippy-tile map widget (GTK 4 `do_snapshot`).

Features:
- Uses GTK 4 `Gtk.Widget.do_snapshot()` + `Gdk.Texture` LRU cache (320 tiles) so
  fractional scroll-wheel zooming and panning are GPU-scaled and silky smooth.
- Cursor-anchored wheel zoom, kinetic drag-pan, double-click zoom, and smooth
  cubic ease-out `fly_to(lat, lon, zoom)` for continent tabs and station focus.
- Parent-tile fallback scaling while newly requested tiles download asynchronously
  through the rate-limited `TileFetcher`.
- Supports multi-layer skins (base tiles + a label overlay, e.g. Hybrid or the Esri Canvas skins).
- Optional crisp Natural Earth vector country borders overlay (ON by default),
  pre-projected to normalized Mercator and viewport-culled, wrapping seamlessly
  across +/-180 degrees so Oceania is never split.
- Clustered radio beacons, expanding active broadcast radar pulse rings, and
  hover tooltips.
"""

from __future__ import annotations

import collections
import math
import time
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk, Pango, PangoCairo

from radio.globe_math import (
    MERCATOR_MAX_LAT,
    StationCluster,
    cluster_for_osm,
    lat_to_norm_y,
    lon_to_norm_x,
    norm_x_to_lon,
    norm_y_to_lat,
    shortest_lon_delta,
    wrap_lon,
)
from radio.i18n import _
from radio.map_skins import MapSkin, skin_from_id
from radio.station import RadioStation
from radio.tile_cache import TileFetcher
from radio.world_data import hex_to_rgb, load_world_geometry

TILE_SIZE = 256.0
MIN_ZOOM = 2.0
MAX_TEXTURE_LRU = 1024
# Smooth down-scaling (mipmaps) for tiles drawn smaller than their pixels; GTK >= 4.10
_TRILINEAR = getattr(Gsk.ScalingFilter, "TRILINEAR", None)


class OsmMapWidget(Gtk.Widget):
    """Interactive OpenStreetMap slippy-tile widget with skins, borders, and radio beacons."""

    def __init__(
        self,
        *,
        tile_fetcher: TileFetcher,
        on_play_station: Callable[[RadioStation], None],
        on_select_cluster: Callable[[StationCluster], None],
        on_viewport_changed: Callable[[], None] | None = None,
        on_clear_selection: Callable[[], None] | None = None,
        on_zoom_changed: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)
        self.set_overflow(Gtk.Overflow.HIDDEN)

        self._fetcher = tile_fetcher
        self._on_play_station = on_play_station
        self._on_select_cluster = on_select_cluster
        self._on_viewport_changed = on_viewport_changed
        self._on_clear_selection = on_clear_selection
        self._on_zoom_changed = on_zoom_changed
        self._last_singleton_hit: tuple[float, RadioStation] | None = None

        # Camera in geographic coordinates + fractional zoom
        self.center_lat: float = 20.0
        self.center_lon: float = 10.0
        self.zoom: float = 2.4
        self._last_reported_zoom: float = 2.4

        self._skin: MapSkin = skin_from_id("dark")
        self._accent_hex: str = "#89b4fa"
        self._is_dark: bool = True
        self._show_borders: bool = True

        self._stations: list[RadioStation] = []
        self._clusters: list[StationCluster] = []
        self._cluster_zoom_int: int = -1
        self._active_station: RadioStation | None = None
        self._is_playing: bool = False
        self._selected_cluster: StationCluster | None = None
        self._selected_uuids: frozenset[str] = frozenset()
        self._hovered_cluster: StationCluster | None = None
        self._hover_pos: tuple[float, float] | None = None

        # In-memory Gdk.Texture LRU: (skin_id, layer, z, x, y) -> Gdk.Texture
        self._textures: collections.OrderedDict[tuple[str, str, int, int, int], Gdk.Texture] = collections.OrderedDict()

        # Tick / fly-to / inertia state
        self._active_visible: bool = False
        self._tick_id: int = 0
        self._last_tick: float = 0.0
        self._pulse_phase: float = 0.0

        self._dragging: bool = False
        self._drag_moved: bool = False
        self._drag_last: tuple[float, float] = (0.0, 0.0)
        self._drag_last_t: float = 0.0
        self._vel_x: float = 0.0
        self._vel_y: float = 0.0

        self._fly_t0: float = 0.0
        self._fly_dur: float = 0.55
        self._fly_from: tuple[float, float, float] | None = None
        self._fly_to: tuple[float, float, float] | None = None

        self._setup_gestures()

    def _setup_gestures(self) -> None:
        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", self._on_click_released)
        self.add_controller(click)

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.add_controller(scroll)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    def _ensure_ticker(self) -> None:
        if self._active_visible and self._tick_id == 0:
            self._last_tick = time.monotonic()
            self._tick_id = self.add_tick_callback(self._on_tick)

    def _start_ticker(self) -> None:
        self._ensure_ticker()

    def set_active_visible(self, visible: bool) -> None:
        self._active_visible = bool(visible)
        if self._active_visible:
            self._last_tick = time.monotonic()
            if self._is_playing or self._fly_from is not None:
                self._ensure_ticker()
            self.queue_draw()
        elif self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def set_skin_and_theme(self, skin: MapSkin, accent_hex: str, is_dark: bool) -> None:
        changed_skin = skin.id != self._skin.id
        self._skin = skin
        self._accent_hex = accent_hex
        self._is_dark = is_dark
        if self.zoom > skin.max_zoom:
            self.zoom = float(skin.max_zoom)
        if changed_skin:
            self._fetcher.bump_generation()
        self.queue_draw()

    def set_show_borders(self, show: bool) -> None:
        self._show_borders = bool(show)
        self.queue_draw()

    def set_stations(self, stations: list[RadioStation]) -> None:
        self._stations = list(stations)
        self._selected_cluster = None
        self._selected_uuids = frozenset()
        self._hovered_cluster = None
        self._cluster_zoom_int = -1
        self._rebuild_clusters()
        self.queue_draw()

    def set_playback(self, station: RadioStation | None, is_playing: bool) -> None:
        self._active_station = station
        self._is_playing = bool(is_playing)
        if self._is_playing:
            self._ensure_ticker()
        self.queue_draw()

    def set_selected_cluster(self, cluster: StationCluster | None) -> None:
        self._selected_cluster = cluster
        self._selected_uuids = frozenset(s.uuid for s in cluster.stations) if cluster is not None else frozenset()
        self.queue_draw()

    def _notify_zoom(self) -> None:
        if self._on_zoom_changed is not None and abs(self.zoom - self._last_reported_zoom) >= 0.08:
            self._last_reported_zoom = self.zoom
            self._on_zoom_changed(self.zoom)

    def _is_cluster_selected(self, cl: StationCluster) -> bool:
        if not self._selected_uuids:
            return False
        if cl is self._selected_cluster:
            return True
        return any(s.uuid in self._selected_uuids for s in cl.stations)

    def on_tile_downloaded(self, skin_id: str, layer: str, z: int, x: int, y: int, data: bytes) -> None:
        """Decode Gdk.Texture on TileFetcher worker thread and hand ready texture to main loop."""
        try:
            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
        except Exception:
            return
        GLib.idle_add(self._install_texture, skin_id, layer, z, x, y, tex)

    def _install_texture(self, skin_id: str, layer: str, z: int, x: int, y: int, tex: Gdk.Texture) -> bool:
        key = (skin_id, layer, z, x, y)
        self._textures[key] = tex
        self._textures.move_to_end(key)
        while len(self._textures) > MAX_TEXTURE_LRU:
            self._textures.popitem(last=False)
        if skin_id == self._skin.id and self._active_visible:
            self.queue_draw()
        return False

    def _get_or_fetch_texture(self, skin_id: str, layer: str, z: int, x: int, y: int) -> Gdk.Texture | None:
        n = 1 << z
        wx = x % n
        key = (skin_id, layer, z, wx, y)
        tex = self._textures.get(key)
        if tex is not None:
            self._textures.move_to_end(key)
            return tex
        # Never block do_snapshot with disk I/O or decode: always enqueue on TileFetcher workers.
        self._fetcher.request_tile(skin_id, layer, z, wx, y)
        return None

    def _rebuild_clusters(self) -> None:
        zi = int(round(self.zoom))
        if zi != self._cluster_zoom_int:
            self._cluster_zoom_int = zi
            self._clusters = cluster_for_osm(self._stations, self.zoom)
            if self._selected_uuids:
                best = None
                best_overlap = 0
                for cl in self._clusters:
                    overlap = sum(1 for s in cl.stations if s.uuid in self._selected_uuids)
                    if overlap > best_overlap:
                        best_overlap = overlap
                        best = cl
                self._selected_cluster = best

    def _world_size(self) -> float:
        return TILE_SIZE * (2.0 ** self.zoom)

    def geo_to_screen(self, lat: float, lon: float, width: float, height: float) -> tuple[float, float]:
        ws = self._world_size()
        cx_world = lon_to_norm_x(self.center_lon) * ws
        cy_world = lat_to_norm_y(self.center_lat) * ws
        px_world = lon_to_norm_x(lon) * ws
        py_world = lat_to_norm_y(lat) * ws

        # Shortest horizontal wrapped delta so Oceania across +/-180 stays unified!
        dx = px_world - cx_world
        if dx > ws * 0.5:
            dx -= ws
        elif dx < -ws * 0.5:
            dx += ws
        return (width * 0.5 + dx, height * 0.5 + (py_world - cy_world))

    def screen_to_geo(self, sx: float, sy: float, width: float, height: float) -> tuple[float, float]:
        ws = self._world_size()
        cx_world = lon_to_norm_x(self.center_lon) * ws
        cy_world = lat_to_norm_y(self.center_lat) * ws
        nx = ((cx_world + (sx - width * 0.5)) / ws) % 1.0
        ny = max(0.0, min(1.0, (cy_world + (sy - height * 0.5)) / ws))
        return (norm_y_to_lat(ny), norm_x_to_lon(nx))

    def fly_to(self, lat: float, lon: float, zoom: float | None = None, duration: float = 0.55) -> None:
        self._vel_x = 0.0
        self._vel_y = 0.0
        target_z = max(MIN_ZOOM, min(float(self._skin.max_zoom), zoom if zoom is not None else self.zoom))
        self._fly_from = (self.center_lat, self.center_lon, self.zoom)
        self._fly_to = (max(-80.0, min(80.0, lat)), wrap_lon(lon), target_z)
        self._fly_t0 = time.monotonic()
        self._fly_dur = max(0.08, duration)
        self._fetcher.bump_generation()
        self._ensure_ticker()
        self.queue_draw()

    def zoom_by(self, delta: float, anchor: tuple[float, float] | None = None) -> None:
        w = max(1.0, float(self.get_width()))
        h = max(1.0, float(self.get_height()))
        new_z = max(MIN_ZOOM, min(float(self._skin.max_zoom), self.zoom + delta))
        if abs(new_z - self.zoom) < 1e-4:
            return
        self._fly_from = None
        self._fly_to = None
        if anchor is not None:
            ax, ay = anchor
            lat_a, lon_a = self.screen_to_geo(ax, ay, w, h)
            self.zoom = new_z
            ws = self._world_size()
            px_a = lon_to_norm_x(lon_a) * ws
            py_a = lat_to_norm_y(lat_a) * ws
            cx_new = (px_a - (ax - w * 0.5)) / ws
            cy_new = (py_a - (ay - h * 0.5)) / ws
            self.center_lon = norm_x_to_lon(cx_new % 1.0)
            self.center_lat = max(-80.0, min(80.0, norm_y_to_lat(cy_new)))
        else:
            self.zoom = new_z
        self._fetcher.bump_generation()
        self._rebuild_clusters()
        self._notify_zoom()
        self.queue_draw()

    def nudge(self, dpx_x: float, dpx_y: float) -> None:
        self._fly_from = None
        self._fly_to = None
        self._vel_x = 0.0
        self._vel_y = 0.0
        self._pan_by(dpx_x, dpx_y)
        self._fetcher.bump_generation()
        self.queue_draw()

    def _pan_by(self, dx: float, dy: float) -> None:
        ws = self._world_size()
        cx = (lon_to_norm_x(self.center_lon) * ws - dx) / ws
        cy = (lat_to_norm_y(self.center_lat) * ws - dy) / ws
        self.center_lon = norm_x_to_lon(cx % 1.0)
        self.center_lat = max(-80.0, min(80.0, norm_y_to_lat(max(0.02, min(0.98, cy)))))

    # --- Input gestures ---

    def _on_drag_begin(self, _gesture, _x: float, _y: float) -> None:
        self._dragging = True
        self._drag_moved = False
        self._drag_last = (0.0, 0.0)
        self._drag_last_t = time.monotonic()
        self._vel_x = 0.0
        self._vel_y = 0.0
        self._fly_from = None
        self._fly_to = None
        self.set_cursor_from_name("grabbing")

    def _on_drag_update(self, _gesture, ox: float, oy: float) -> None:
        dx = ox - self._drag_last[0]
        dy = oy - self._drag_last[1]
        if abs(ox) > 4.0 or abs(oy) > 4.0:
            self._drag_moved = True
        now = time.monotonic()
        dt = max(0.004, now - self._drag_last_t)
        self._drag_last = (ox, oy)
        self._drag_last_t = now
        self._pan_by(dx, dy)
        self._vel_x = self._vel_x * 0.5 + max(-1800.0, min(1800.0, (dx / dt) * 0.5)) * 0.5
        self._vel_y = self._vel_y * 0.5 + max(-1800.0, min(1800.0, (dy / dt) * 0.5)) * 0.5
        self.queue_draw()

    def _on_drag_end(self, _gesture, _ox: float, _oy: float) -> None:
        self._dragging = False
        self.set_cursor_from_name("pointer" if self._hovered_cluster is not None else "grab")
        if not self._drag_moved:
            self._vel_x = 0.0
            self._vel_y = 0.0
        else:
            self._ensure_ticker()
        self._fetcher.bump_generation()
        if self._on_viewport_changed:
            self._on_viewport_changed()
        self.queue_draw()

    def _on_scroll(self, ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if dy == 0:
            return False
        unit = ctrl.get_unit()
        scale = 0.015 if unit == Gdk.ScrollUnit.SURFACE else 0.55
        step = max(-1.5, min(1.5, -dy * scale))
        anchor = self._hover_pos
        if anchor is None:
            anchor = (float(self.get_width()) * 0.5, float(self.get_height()) * 0.5)
        self.zoom_by(step, anchor=anchor)
        return True

    def _hit_cluster(self, sx: float, sy: float) -> StationCluster | None:
        w = float(self.get_width())
        h = float(self.get_height())
        best: StationCluster | None = None
        best_dist = float("inf")
        for cl in reversed(self._clusters):
            px, py = self.geo_to_screen(cl.lat, cl.lon, w, h)
            if px < -28 or px > w + 28 or py < -28 or py > h + 28:
                continue
            d = math.hypot(px - sx, py - sy)
            hit_r = max(13.0, 6.0 + math.log1p(cl.count) * 2.5)
            if d <= hit_r and d < best_dist:
                best_dist = d
                best = cl
        return best

    def _on_click_released(self, _gesture, n_press: int, x: float, y: float) -> None:
        if self._drag_moved:
            self._last_singleton_hit = None
            return
        hit = self._hit_cluster(x, y)
        now = time.monotonic()
        if n_press >= 2:
            last = self._last_singleton_hit
            self._last_singleton_hit = None
            if last is not None and (now - last[0]) <= 0.8:
                self._on_play_station(last[1])
                return
            if hit is None or hit.count > 1:
                lat, lon = self.screen_to_geo(x, y, float(self.get_width()), float(self.get_height()))
                self.fly_to(lat, lon, zoom=min(float(self._skin.max_zoom), self.zoom + 1.5), duration=0.35)
                return
        if hit is not None:
            if hit.count == 1:
                self._selected_cluster = None
                self._selected_uuids = frozenset()
                self._last_singleton_hit = (now, hit.primary) if n_press == 1 else None
                self._on_play_station(hit.primary)
            else:
                self._last_singleton_hit = None
                self._selected_cluster = hit
                self._selected_uuids = frozenset(s.uuid for s in hit.stations)
                self._on_select_cluster(hit)
                self.fly_to(hit.lat, hit.lon, zoom=min(float(self._skin.max_zoom), max(self.zoom + 1.4, 5.5)), duration=0.45)
            self.queue_draw()
        else:
            self._last_singleton_hit = None
            if self._selected_cluster is not None or self._selected_uuids:
                self._selected_cluster = None
                self._selected_uuids = frozenset()
                if self._on_clear_selection is not None:
                    self._on_clear_selection()
                self.queue_draw()

    def _on_motion(self, _ctrl, x: float, y: float) -> None:
        self._hover_pos = (x, y)
        hit = self._hit_cluster(x, y)
        if hit != self._hovered_cluster:
            self._hovered_cluster = hit
            self.set_cursor_from_name("pointer" if hit is not None else "grab")
            self.queue_draw()
        elif hit is not None:
            self.queue_draw()

    def _on_leave(self, _ctrl) -> None:
        self._hover_pos = None
        if self._hovered_cluster is not None:
            self._hovered_cluster = None
            self.set_cursor_from_name(None)
            self.queue_draw()

    # --- Tick loop ---

    def _on_tick(self, _widget, _clock) -> bool:
        if not self._active_visible:
            self._tick_id = 0
            return False

        now = time.monotonic()
        dt = min(0.05, max(0.001, now - self._last_tick))
        self._last_tick = now
        needs_draw = False

        if self._is_playing:
            self._pulse_phase = (self._pulse_phase + dt * 0.85) % 1.0
            needs_draw = True

        if self._fly_from is not None and self._fly_to is not None:
            raw_t = (now - self._fly_t0) / self._fly_dur
            if raw_t >= 1.0:
                self.center_lat, self.center_lon, self.zoom = self._fly_to
                self._fly_from = None
                self._fly_to = None
                self._fetcher.bump_generation()
                if self._on_viewport_changed:
                    self._on_viewport_changed()
            else:
                eased = 1.0 - (1.0 - raw_t) ** 3
                f_lat, f_lon, f_z = self._fly_from
                t_lat, t_lon, t_z = self._fly_to
                self.center_lat = f_lat + (t_lat - f_lat) * eased
                self.center_lon = wrap_lon(f_lon + shortest_lon_delta(f_lon, t_lon) * eased)
                self.zoom = f_z + (t_z - f_z) * eased
            self._rebuild_clusters()
            self._notify_zoom()
            needs_draw = True
        elif not self._dragging and (abs(self._vel_x) > 8.0 or abs(self._vel_y) > 8.0):
            self._pan_by(self._vel_x * dt, self._vel_y * dt)
            damp = 0.04 ** dt
            self._vel_x *= damp
            self._vel_y *= damp
            if abs(self._vel_x) <= 8.0:
                self._vel_x = 0.0
            if abs(self._vel_y) <= 8.0:
                self._vel_y = 0.0
            needs_draw = True

        if needs_draw:
            self.queue_draw()
            return True

        self._tick_id = 0
        return False

    # --- GPU snapshot rendering ---

    def _draw_tile_layer(
        self,
        snapshot: Gtk.Snapshot,
        layer: str,
        tile_z: int,
        scale: float,
        cx_world: float,
        cy_world: float,
        width: float,
        height: float,
    ) -> None:
        n = 1 << tile_z
        tile_px = TILE_SIZE * scale
        half_w = width * 0.5
        half_h = height * 0.5

        tx0 = int(math.floor((cx_world - half_w) / tile_px))
        tx1 = int(math.floor((cx_world + half_w) / tile_px))
        ty0 = max(0, int(math.floor((cy_world - half_h) / tile_px)))
        ty1 = min(n - 1, int(math.floor((cy_world + half_h) / tile_px)))

        rect = Graphene.Rect()
        for ty in range(ty0, ty1 + 1):
            sy = half_h + (ty * tile_px - cy_world)
            for tx in range(tx0, tx1 + 1):
                sx = half_w + (tx * tile_px - cx_world)
                wx = tx % n
                tex = self._get_or_fetch_texture(self._skin.id, layer, tile_z, wx, ty)
                if tex is not None:
                    rect.init(sx, sy, tile_px + 0.6, tile_px + 0.6)
                    self._append_tile(snapshot, tex, rect)
                elif layer == "base" and tile_z > 2:
                    # Parent-tile fallback while child downloads
                    self._draw_parent_fallback(snapshot, tile_z, wx, ty, sx, sy, tile_px)

    def _draw_parent_fallback(
        self,
        snapshot: Gtk.Snapshot,
        tile_z: int,
        wx: int,
        ty: int,
        sx: float,
        sy: float,
        tile_px: float,
    ) -> None:
        for dz in (1, 2, 3):
            pz = tile_z - dz
            if pz < 2:
                break
            factor = 1 << dz
            px = wx >> dz
            py = ty >> dz
            tex = self._textures.get((self._skin.id, "base", pz, px, py))
            if tex is not None:
                sub_x = wx - (px << dz)
                sub_y = ty - (py << dz)
                clip_r = Graphene.Rect()
                clip_r.init(sx, sy, tile_px + 0.5, tile_px + 0.5)
                snapshot.push_clip(clip_r)
                full_r = Graphene.Rect()
                full_r.init(
                    sx - sub_x * tile_px,
                    sy - sub_y * tile_px,
                    tile_px * factor,
                    tile_px * factor,
                )
                self._append_tile(snapshot, tex, full_r)
                snapshot.pop()
                return

    @staticmethod
    def _append_tile(snapshot: Gtk.Snapshot, tex: Gdk.Texture, rect: Graphene.Rect) -> None:
        if _TRILINEAR is not None:
            snapshot.append_scaled_texture(tex, _TRILINEAR, rect)
        else:
            snapshot.append_texture(tex, rect)

    def _tile_zoom(self, extra_levels: int) -> int:
        """Tile level for the current zoom: rounded (so tiles are scaled by at most ~1.41x),
        plus extra levels for sharp imagery on HiDPI screens."""
        z = int(math.floor(self.zoom + extra_levels + 0.5))
        return max(2, min(self._skin.max_zoom, z))

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        w = float(self.get_width())
        h = float(self.get_height())
        if w <= 2.0 or h <= 2.0:
            return

        bounds = Graphene.Rect()
        bounds.init(0.0, 0.0, w, h)

        # Solid ocean background while initial tiles arrive
        bg_rgb = hex_to_rgb(self._skin.globe_ocean_pole)
        bg_rgba = Gdk.RGBA()
        bg_rgba.red, bg_rgba.green, bg_rgba.blue, bg_rgba.alpha = bg_rgb[0], bg_rgb[1], bg_rgb[2], 1.0
        snapshot.append_color(bg_rgba, bounds)

        # Text-free imagery loads one level deeper per doubling of the screen scale
        # (crisp on HiDPI); tiles with labels keep their level so text stays readable.
        hidpi_extra = int(round(math.log2(max(1, self.get_scale_factor())))) if self._skin.hidpi_base else 0
        base_z = self._tile_zoom(hidpi_extra)
        label_z = self._tile_zoom(0)
        ws = self._world_size()
        cx_world = lon_to_norm_x(self.center_lon) * ws
        cy_world = lat_to_norm_y(self.center_lat) * ws

        # 1. Base map tiles (GPU textures)
        self._draw_tile_layer(snapshot, "base", base_z, 2.0 ** (self.zoom - base_z), cx_world, cy_world, w, h)

        # 2. Vector country borders & overlays (Cairo)
        cr = snapshot.append_cairo(bounds)
        if self._show_borders:
            self._draw_country_borders(cr, w, h, ws, cx_world, cy_world)

        # 3. Label overlay tiles (drawn above borders so country/city labels stay crisp!)
        if self._skin.overlay_url:
            self._draw_tile_layer(snapshot, "overlay", label_z, 2.0 ** (self.zoom - label_z), cx_world, cy_world, w, h)
            cr = snapshot.append_cairo(bounds)

        # 4. Radio station clusters, active broadcast radar pulse, and hover tooltip
        self._draw_stations(cr, w, h)

    def _draw_country_borders(
        self,
        cr: cairo.Context,
        w: float,
        h: float,
        ws: float,
        cx_world: float,
        cy_world: float,
    ) -> None:
        geom = load_world_geometry()
        if not geom.mercator_borders:
            return
        half_w = w * 0.5
        half_h = h * 0.5
        # Determine which wrapped world copies intersect viewport (handles Oceania +/-180 seamlessly)
        min_copy = int(math.floor((cx_world - half_w) / ws))
        max_copy = int(math.floor((cx_world + half_w) / ws))
        vis_min_y = max(0.0, (cy_world - half_h) / ws)
        vis_max_y = min(1.0, (cy_world + half_h) / ws)

        br, bg, bb, ba = self._skin.border_rgba
        cr.save()
        cr.set_source_rgba(br, bg, bb, ba)
        cr.set_line_width(1.15 if self.zoom < 5.0 else 1.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)

        for copy_idx in range(min_copy, max_copy + 1):
            x_offset = copy_idx * ws
            vis_min_x = (cx_world - half_w - x_offset) / ws
            vis_max_x = (cx_world + half_w - x_offset) / ws
            for ring in geom.mercator_borders:
                if ring.max_y < vis_min_y or ring.min_y > vis_max_y:
                    continue
                if ring.max_x < vis_min_x or ring.min_x > vis_max_x:
                    continue
                pts = ring.points
                sx0 = half_w + (pts[0][0] * ws + x_offset - cx_world)
                sy0 = half_h + (pts[0][1] * ws - cy_world)
                cr.move_to(sx0, sy0)
                for nx, ny in pts[1:]:
                    cr.line_to(half_w + (nx * ws + x_offset - cx_world), half_h + (ny * ws - cy_world))
        cr.stroke()
        cr.restore()

    def _draw_stations(self, cr: cairo.Context, w: float, h: float) -> None:
        self._rebuild_clusters()
        accent_rgb = hex_to_rgb(self._accent_hex)
        beacon_rgb = (0.20, 0.85, 0.62) if self._skin.is_dark else (0.04, 0.62, 0.42)
        active_uuid = self._active_station.uuid if self._active_station else None

        for cl in self._clusters:
            sx, sy = self.geo_to_screen(cl.lat, cl.lon, w, h)
            if sx < -28 or sx > w + 28 or sy < -28 or sy > h + 28:
                continue
            is_hov = cl is self._hovered_cluster
            is_sel = self._is_cluster_selected(cl)
            has_active = active_uuid is not None and any(s.uuid == active_uuid for s in cl.stations)
            color = accent_rgb if (is_sel or has_active) else beacon_rgb

            glow_w = min(1.0, math.log1p(cl.count) / 4.2)
            dot_r = 3.6 + glow_w * 5.2 + (2.0 if (is_hov or is_sel) else 0.0)

            # Glow halo
            halo_r = dot_r * (2.9 if (is_hov or is_sel) else 2.3)
            pat = cairo.RadialGradient(sx, sy, dot_r * 0.2, sx, sy, halo_r)
            pat.add_color_stop_rgba(0.0, color[0], color[1], color[2], 0.50)
            pat.add_color_stop_rgba(1.0, color[0], color[1], color[2], 0.0)
            cr.set_source(pat)
            cr.arc(sx, sy, halo_r, 0, 2 * math.pi)
            cr.fill()

            # Contrast outline for readability on satellite / bright skins
            cr.set_source_rgba(0.05, 0.07, 0.12, 0.72)
            cr.arc(sx, sy, dot_r + 1.2, 0, 2 * math.pi)
            cr.fill()

            # Core dot
            cr.set_source_rgba(color[0], color[1], color[2], 0.96)
            cr.arc(sx, sy, dot_r, 0, 2 * math.pi)
            cr.fill()

            # Show count inside larger clusters
            if cl.count >= 10 and dot_r >= 7.2:
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(8.5)
                label = str(cl.count) if cl.count < 1000 else f"{cl.count // 1000}k"
                te = cr.text_extents(label)
                cr.set_source_rgba(0.04, 0.06, 0.10, 0.95)
                cr.move_to(sx - te.width * 0.5 - te.x_bearing, sy + te.height * 0.5)
                cr.show_text(label)
            elif cl.count >= 3 or is_hov or is_sel:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.90)
                cr.arc(sx, sy, dot_r * 0.36, 0, 2 * math.pi)
                cr.fill()

            if is_hov or is_sel:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
                cr.set_line_width(1.8)
                cr.arc(sx, sy, dot_r + 3.2, 0, 2 * math.pi)
                cr.stroke()

        # Active broadcast beacon + dual radar pulses
        if self._active_station and self._active_station.has_geo:
            ax, ay = self.geo_to_screen(
                self._active_station.lat or 0.0,
                self._active_station.lon or 0.0,
                w,
                h,
            )
            if -40 <= ax <= w + 40 and -40 <= ay <= h + 40:
                if self._is_playing:
                    for offset in (0.0, 0.5):
                        phase = (self._pulse_phase + offset) % 1.0
                        pr = 8.0 + phase * 28.0
                        pa = (1.0 - phase) * 0.78
                        cr.set_source_rgba(accent_rgb[0], accent_rgb[1], accent_rgb[2], pa)
                        cr.set_line_width(2.2 - phase * 1.1)
                        cr.arc(ax, ay, pr, 0, 2 * math.pi)
                        cr.stroke()
                cr.set_source_rgba(0.05, 0.07, 0.12, 0.85)
                cr.arc(ax, ay, 8.2, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(accent_rgb[0], accent_rgb[1], accent_rgb[2], 1.0)
                cr.arc(ax, ay, 6.8, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
                cr.arc(ax, ay, 2.8, 0, 2 * math.pi)
                cr.fill()

        if self._hovered_cluster is not None and self._hover_pos is not None:
            self._draw_tooltip(cr, w, h, self._hovered_cluster, self._hover_pos)

    def _draw_tooltip(
        self,
        cr: cairo.Context,
        width: float,
        height: float,
        cl: StationCluster,
        pos: tuple[float, float],
    ) -> None:
        primary = cl.primary
        title = primary.display_name
        if cl.count == 1:
            sub = primary.location_label or primary.quality_label
            if primary.estimated_geo:
                sub = f"{sub} · {_('approx.')}" if sub else _("approx.")
        else:
            sub = _("{0} stations · {1}").format(cl.count, primary.location_label or primary.country)

        pad_x, pad_y = 10.0, 7.0
        max_text_w = 265

        l_title = PangoCairo.create_layout(cr)
        l_title.set_font_description(Pango.FontDescription.from_string("Sans Bold 9.5"))
        l_title.set_ellipsize(Pango.EllipsizeMode.END)
        l_title.set_width(max_text_w * Pango.SCALE)
        l_title.set_text(title, -1)
        tw1, th1 = l_title.get_pixel_size()

        l_sub = None
        tw2, th2 = 0, 0
        if sub:
            l_sub = PangoCairo.create_layout(cr)
            l_sub.set_font_description(Pango.FontDescription.from_string("Sans 8.5"))
            l_sub.set_ellipsize(Pango.EllipsizeMode.END)
            l_sub.set_width(max_text_w * Pango.SCALE)
            l_sub.set_text(sub, -1)
            tw2, th2 = l_sub.get_pixel_size()

        box_w = min(295.0, max(tw1, tw2) + pad_x * 2)
        box_h = pad_y * 2 + th1 + (th2 + 2.0 if l_sub else 0.0)
        tx = min(width - box_w - 10.0, max(10.0, pos[0] + 14.0))
        ty = min(height - box_h - 10.0, max(10.0, pos[1] - box_h - 10.0))

        cr.save()
        bg = (0.09, 0.11, 0.16, 0.95) if self._is_dark else (0.98, 0.98, 0.99, 0.96)
        fg = (0.95, 0.97, 1.0, 1.0) if self._is_dark else (0.10, 0.13, 0.19, 1.0)
        mut = (0.80, 0.85, 0.92, 1.0) if self._is_dark else (0.26, 0.31, 0.40, 1.0)
        acc = hex_to_rgb(self._accent_hex)

        rad = 7.0
        cr.new_sub_path()
        cr.arc(tx + box_w - rad, ty + rad, rad, -math.pi / 2, 0)
        cr.arc(tx + box_w - rad, ty + box_h - rad, rad, 0, math.pi / 2)
        cr.arc(tx + rad, ty + box_h - rad, rad, math.pi / 2, math.pi)
        cr.arc(tx + rad, ty + rad, rad, math.pi, 3 * math.pi / 2)
        cr.close_path()
        cr.set_source_rgba(*bg)
        cr.fill_preserve()
        cr.set_source_rgba(acc[0], acc[1], acc[2], 0.60)
        cr.set_line_width(1.0)
        cr.stroke()

        cr.set_source_rgba(*fg)
        cr.move_to(tx + pad_x, ty + pad_y)
        PangoCairo.show_layout(cr, l_title)
        if l_sub is not None:
            cr.set_source_rgba(*mut)
            cr.move_to(tx + pad_x, ty + pad_y + th1 + 2.0)
            PangoCairo.show_layout(cr, l_sub)
        cr.restore()
