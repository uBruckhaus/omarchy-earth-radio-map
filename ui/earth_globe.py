"""Animated 3D Earth Atlas Globe widget (GTK 4 + PyCairo + NumPy fast raycaster).

Matches Maprisma Radio's animated 3D globe:
- Orthographic 3D sphere with precomputed per-pixel diffuse/specular/Fresnel lighting
  and atmospheric rim halo (falls back cleanly to pure-Cairo vector globe if numpy
  is unavailable).
- Drag rotation with kinetic momentum inertia, idle auto-rotation (pauses on hover,
  drag, fly-to, or active playback), smooth ease-out cubic fly-to animation,
  scroll-wheel zoom, and double-click fly & zoom.
- Spatial station clusters with glowing beacons, active broadcast dual staggered
  radar pulse rings, and floating hover tooltip.
- Ticking driven by GTK `add_tick_callback` and completely paused when hidden.
"""

from __future__ import annotations

import math
import time
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gtk, Pango, PangoCairo

from radio.globe_math import (
    DEG2RAD,
    GlobeCamera,
    StationCluster,
    clamp_lat,
    cluster_for_globe,
    globe_zoom_tier,
    subsolar_vector,
    wrap_lon,
)
from radio.i18n import _
from radio.map_skins import MapSkin, skin_from_id
from radio.station import RadioStation
from radio.world_data import bake_equirectangular_texture, hex_to_rgb, load_world_geometry

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]


class _SphereLookup:
    """Precomputed unit-sphere coordinates and fixed viewer-space lighting for a given pixel box."""

    def __init__(self, size: int, radius: float, is_dark: bool, halo_rgb: tuple[float, float, float]) -> None:
        self.size = size
        self.radius = radius
        self.is_dark = is_dark
        self.halo_rgb = halo_rgb

        half = size * 0.5
        coords = (np.arange(size, dtype=np.float32) + 0.5 - half) / max(1.0, radius)
        gx, gy = np.meshgrid(coords, -coords)
        r2 = gx * gx + gy * gy
        r = np.sqrt(r2)

        inside = r2 <= 1.0
        self.inside = inside
        self.idx_inside = np.flatnonzero(inside)

        px = gx.ravel()[self.idx_inside]
        py = gy.ravel()[self.idx_inside]
        pz = np.sqrt(np.maximum(0.0, 1.0 - (px * px + py * py)))
        self.px = px
        self.py = py
        self.pz = pz

        # Fixed directional key light matching Maprisma Radio shaders/earth.frag
        lx, ly, lz = -0.42, 0.44, 0.79
        ln = math.sqrt(lx * lx + ly * ly + lz * lz)
        lx, ly, lz = lx / ln, ly / ln, lz / ln

        ndotl = np.maximum(0.0, px * lx + py * ly + pz * lz)
        if is_dark:
            self.diffuse = (0.56 + 0.54 * ndotl).astype(np.float32)
        else:
            self.diffuse = (0.76 + 0.28 * ndotl).astype(np.float32)

        # Blinn-Phong specular highlight (view vector = (0, 0, 1))
        hx, hy, hz = lx, ly, lz + 1.0
        hn = math.sqrt(hx * hx + hy * hy + hz * hz)
        hx, hy, hz = hx / hn, hy / hn, hz / hn
        ndoth = np.maximum(0.0, px * hx + py * hy + pz * hz)
        self.spec = ((ndoth ** 24.0) * (0.20 if is_dark else 0.14)).astype(np.float32)

        # Fresnel atmospheric rim glow
        self.rim = (np.power(np.maximum(0.0, 1.0 - pz), 2.7) * (0.48 if is_dark else 0.30)).astype(np.float32)

        # Anti-aliased limb edge alpha
        edge_px = 1.6 / max(1.0, radius)
        r_in = r.ravel()[self.idx_inside]
        self.edge_alpha = np.clip((1.0 - r_in) / edge_px, 0.0, 1.0).astype(np.float32)

        # Outer atmospheric halo ring (1.0 < r <= 1.15)
        halo_mask = (r > 0.99) & (r <= 1.16)
        self.idx_halo = np.flatnonzero(halo_mask)
        dist = np.maximum(0.0, r.ravel()[self.idx_halo] - 1.0)
        halo_a = np.exp(-dist * 22.0) * (0.46 if is_dark else 0.26)
        # Fade inside 1.0 smoothly so it blends with limb anti-aliasing
        halo_a = np.where(r.ravel()[self.idx_halo] < 1.0, halo_a * (1.0 - np.clip((1.0 - r.ravel()[self.idx_halo]) / edge_px, 0.0, 1.0)), halo_a)
        self.halo_alpha = np.clip(halo_a, 0.0, 1.0).astype(np.float32)

        # Preallocated output BGRA buffer (size x size x 4)
        self.bgra = np.zeros((size * size, 4), dtype=np.uint8)
        # Pre-paint halo pixels once (static across camera rotations!)
        hr, hg, hb = halo_rgb
        ha = self.halo_alpha
        self.halo_b = np.clip(hb * ha * 255.0, 0, 255).astype(np.uint8)
        self.halo_g = np.clip(hg * ha * 255.0, 0, 255).astype(np.uint8)
        self.halo_r = np.clip(hr * ha * 255.0, 0, 255).astype(np.uint8)
        self.halo_a_u8 = np.clip(ha * 255.0, 0, 255).astype(np.uint8)


class EarthGlobeWidget(Gtk.DrawingArea):
    """Interactive 3D Earth Atlas widget."""

    def __init__(
        self,
        *,
        on_play_station: Callable[[RadioStation], None],
        on_select_cluster: Callable[[StationCluster], None],
        on_clear_selection: Callable[[], None] | None = None,
        on_zoom_changed: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)
        self.set_draw_func(self._on_draw)

        self._on_play_station = on_play_station
        self._on_select_cluster = on_select_cluster
        self._on_clear_selection = on_clear_selection
        self._on_zoom_changed = on_zoom_changed

        self.camera = GlobeCamera(center_lat=30.0, center_lon=10.0, zoom=1.05)
        self._last_reported_zoom = 1.05
        self._auto_rotate = True
        self._day_night = True
        self._skin: MapSkin = skin_from_id("dark")
        self._accent_hex = "#89b4fa"
        self._is_dark = True

        self._stations: list[RadioStation] = []
        self._clusters: list[StationCluster] = []
        self._cluster_tier = -1
        self._active_station: RadioStation | None = None
        self._is_playing = False
        self._selected_cluster: StationCluster | None = None
        self._selected_uuids: frozenset[str] = frozenset()
        self._hovered_cluster: StationCluster | None = None
        self._hover_pos: tuple[float, float] = (0.0, 0.0)
        self._last_singleton_hit: tuple[float, RadioStation] | None = None

        # Animation state
        self._active_visible = True
        self._tick_id: int = 0
        self._last_tick: float = 0.0
        self._pulse_phase: float = 0.0

        # Drag & inertia
        self._dragging = False
        self._drag_moved = False
        self._drag_last: tuple[float, float] = (0.0, 0.0)
        self._drag_last_t: float = 0.0
        self._vel_lon: float = 0.0
        self._vel_lat: float = 0.0

        # Fly-to animation
        self._fly_start: GlobeCamera | None = None
        self._fly_end: GlobeCamera | None = None
        self._fly_t0: float = 0.0
        self._fly_dur: float = 0.68

        # Cached equirectangular texture & lookup
        self._tex_surface: cairo.ImageSurface | None = None
        self._tex_rgb = None
        self._tex_key: tuple[str, str] | None = None
        self._lookup_full: _SphereLookup | None = None
        self._lookup_drag: _SphereLookup | None = None
        self._sphere_surface: cairo.ImageSurface | None = None
        self._sphere_key: tuple[float, float, float, int, str, str, bool] | None = None

        self._setup_gestures()
        self._start_ticker()

    def _setup_gestures(self) -> None:
        # Drag rotation
        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

        # Click / Double-click
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", self._on_click_released)
        self.add_controller(click)

        # Scroll zoom
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.add_controller(scroll)

        # Hover motion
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
            self._ensure_ticker()
            self.queue_draw()
        elif self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def set_skin_and_theme(self, skin: MapSkin, accent_hex: str, is_dark: bool) -> None:
        self._skin = skin
        self._accent_hex = accent_hex
        self._is_dark = is_dark
        self._tex_key = None
        self._lookup_full = None
        self._lookup_drag = None
        self._sphere_key = None
        self.queue_draw()

    def set_auto_rotate(self, enabled: bool) -> None:
        self._auto_rotate = bool(enabled)
        if self._auto_rotate:
            self._ensure_ticker()

    def set_day_night(self, enabled: bool) -> None:
        self._day_night = bool(enabled)
        self._sphere_key = None
        self.queue_draw()

    def set_stations(self, stations: list[RadioStation]) -> None:
        self._stations = list(stations)
        self._selected_cluster = None
        self._selected_uuids = frozenset()
        self._hovered_cluster = None
        self._cluster_tier = -1
        self._rebuild_clusters()
        if self._auto_rotate:
            self._ensure_ticker()
        self.queue_draw()

    def set_playback(self, station: RadioStation | None, is_playing: bool) -> None:
        self._active_station = station
        self._is_playing = bool(is_playing)
        if self._is_playing or self._auto_rotate:
            self._ensure_ticker()
        self.queue_draw()

    def set_selected_cluster(self, cluster: StationCluster | None) -> None:
        self._selected_cluster = cluster
        self._selected_uuids = frozenset(s.uuid for s in cluster.stations) if cluster is not None else frozenset()
        if cluster is None and self._auto_rotate:
            self._ensure_ticker()
        self.queue_draw()

    def _notify_zoom(self) -> None:
        if self._on_zoom_changed is not None and abs(self.camera.zoom - self._last_reported_zoom) >= 0.04:
            self._last_reported_zoom = self.camera.zoom
            self._on_zoom_changed(self.camera.zoom)

    def _is_cluster_selected(self, cl: StationCluster) -> bool:
        if not self._selected_uuids:
            return False
        if cl is self._selected_cluster:
            return True
        return any(s.uuid in self._selected_uuids for s in cl.stations)

    def _rebuild_clusters(self) -> None:
        tier = globe_zoom_tier(self.camera.zoom)
        if tier != self._cluster_tier:
            self._cluster_tier = tier
            self._clusters = cluster_for_globe(self._stations, self.camera.zoom)
            if self._selected_uuids:
                best = None
                best_overlap = 0
                for cl in self._clusters:
                    overlap = sum(1 for s in cl.stations if s.uuid in self._selected_uuids)
                    if overlap > best_overlap:
                        best_overlap = overlap
                        best = cl
                self._selected_cluster = best

    def fly_to(self, lat: float, lon: float, zoom: float | None = None, duration: float = 0.68) -> None:
        self._vel_lon = 0.0
        self._vel_lat = 0.0
        self._fly_start = GlobeCamera(self.camera.center_lat, self.camera.center_lon, self.camera.zoom)
        target_zoom = zoom if zoom is not None else max(self.camera.zoom, 1.8)
        self._fly_end = GlobeCamera(lat, lon, target_zoom).clamped()
        self._fly_t0 = time.monotonic()
        self._fly_dur = max(0.08, duration)
        self._ensure_ticker()
        self.queue_draw()

    def reset_view(self) -> None:
        self._selected_cluster = None
        self._selected_uuids = frozenset()
        self.fly_to(30.0, 10.0, zoom=1.05, duration=0.55)

    def zoom_by(self, factor: float) -> None:
        target = max(0.85, min(6.0, self.camera.zoom * factor))
        self.fly_to(self.camera.center_lat, self.camera.center_lon, zoom=target, duration=0.22)

    def nudge(self, dlat: float, dlon: float) -> None:
        self._fly_start = None
        self._fly_end = None
        self._vel_lon = 0.0
        self._vel_lat = 0.0
        scale = 1.0 / max(1.0, self.camera.zoom)
        self.camera = GlobeCamera(
            clamp_lat(self.camera.center_lat + dlat * scale, 82.0),
            wrap_lon(self.camera.center_lon + dlon * scale),
            self.camera.zoom,
        )
        self.queue_draw()

    # --- Input handlers ---

    def _on_drag_begin(self, _gesture, x: float, y: float) -> None:
        self._dragging = True
        self._drag_moved = False
        self._drag_last = (0.0, 0.0)
        self._drag_last_t = time.monotonic()
        self._vel_lon = 0.0
        self._vel_lat = 0.0
        self._fly_start = None
        self._fly_end = None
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

        w = max(1, self.get_width())
        h = max(1, self.get_height())
        r = max(40.0, self.camera.radius(w, h))
        deg_per_px = (180.0 / math.pi) / r
        dlon = -dx * deg_per_px
        dlat = dy * deg_per_px
        self.camera = GlobeCamera(
            clamp_lat(self.camera.center_lat + dlat, 82.0),
            wrap_lon(self.camera.center_lon + dlon),
            self.camera.zoom,
        )
        # Exponentially smoothed angular velocity for momentum
        inst_vlon = max(-140.0, min(140.0, (dlon / dt) * 0.55))
        inst_vlat = max(-90.0, min(90.0, (dlat / dt) * 0.55))
        self._vel_lon = self._vel_lon * 0.5 + inst_vlon * 0.5
        self._vel_lat = self._vel_lat * 0.5 + inst_vlat * 0.5
        self.queue_draw()

    def _on_drag_end(self, _gesture, _ox: float, _oy: float) -> None:
        self._dragging = False
        self.set_cursor_from_name("pointer" if self._hovered_cluster is not None else "grab")
        if not self._drag_moved:
            self._vel_lon = 0.0
            self._vel_lat = 0.0
        else:
            self._ensure_ticker()
        self.queue_draw()

    def _on_scroll(self, ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if dy == 0:
            return False
        self._fly_start = None
        self._fly_end = None
        unit = ctrl.get_unit()
        scale = 0.03 if unit == Gdk.ScrollUnit.SURFACE else 1.0
        factor = 1.16 ** max(-3.0, min(3.0, -dy * scale))
        self.camera = GlobeCamera(
            self.camera.center_lat,
            self.camera.center_lon,
            max(0.85, min(6.0, self.camera.zoom * factor)),
        )
        self._rebuild_clusters()
        self._notify_zoom()
        self.queue_draw()
        return True

    def _hit_cluster(self, sx: float, sy: float) -> StationCluster | None:
        w = self.get_width()
        h = self.get_height()
        cx, cy = w * 0.5, h * 0.5
        r = self.camera.radius(w, h)
        best: StationCluster | None = None
        best_dist = float("inf")
        for cl in reversed(self._clusters):
            pt = self.camera.project(cl.lat, cl.lon, cx, cy, r)
            if pt is None:
                continue
            d = math.hypot(pt[0] - sx, pt[1] - sy)
            hit_r = max(13.0, 5.5 + math.log1p(cl.count) * 2.4)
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
                w = self.get_width()
                h = self.get_height()
                geo = self.camera.unproject(x, y, w * 0.5, h * 0.5, self.camera.radius(w, h))
                if geo is not None:
                    self.fly_to(geo[0], geo[1], zoom=min(6.0, self.camera.zoom * 1.65), duration=0.55)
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
                self.fly_to(hit.lat, hit.lon, zoom=max(self.camera.zoom, 2.2), duration=0.55)
            self.queue_draw()
        else:
            self._last_singleton_hit = None
            if self._selected_cluster is not None or self._selected_uuids:
                self._selected_cluster = None
                self._selected_uuids = frozenset()
                if self._on_clear_selection is not None:
                    self._on_clear_selection()
                if self._auto_rotate:
                    self._ensure_ticker()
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
        if self._hovered_cluster is not None:
            self._hovered_cluster = None
            self.set_cursor_from_name(None)
            if self._auto_rotate:
                self._ensure_ticker()
            self.queue_draw()

    def _is_idle_rotating(self) -> bool:
        return (
            self._auto_rotate
            and not self._dragging
            and not self._is_playing
            and self._fly_start is None
            and self._hovered_cluster is None
            and self._selected_cluster is None
        )

    # --- Tick animation loop ---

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

        if self._fly_start is not None and self._fly_end is not None:
            raw_t = (now - self._fly_t0) / self._fly_dur
            if raw_t >= 1.0:
                self.camera = self._fly_end
                self._fly_start = None
                self._fly_end = None
            else:
                eased = 1.0 - (1.0 - raw_t) ** 3
                self.camera = GlobeCamera.lerp(self._fly_start, self._fly_end, eased)
            self._rebuild_clusters()
            self._notify_zoom()
            needs_draw = True
        elif not self._dragging and (abs(self._vel_lon) > 0.15 or abs(self._vel_lat) > 0.15):
            self.camera = GlobeCamera(
                clamp_lat(self.camera.center_lat + self._vel_lat * dt, 82.0),
                wrap_lon(self.camera.center_lon + self._vel_lon * dt),
                self.camera.zoom,
            )
            damp = 0.06 ** dt
            self._vel_lon *= damp
            self._vel_lat *= damp
            if abs(self._vel_lon) <= 0.15:
                self._vel_lon = 0.0
            if abs(self._vel_lat) <= 0.15:
                self._vel_lat = 0.0
            needs_draw = True
        elif self._is_idle_rotating():
            self.camera = GlobeCamera(
                self.camera.center_lat,
                wrap_lon(self.camera.center_lon + 2.8 * dt),
                self.camera.zoom,
            )
            needs_draw = True

        if needs_draw:
            self.queue_draw()
            return True

        # Nothing is animating: stop ticking to keep idle CPU at 0%.
        self._tick_id = 0
        return False

    # --- Rendering ---

    def _ensure_texture(self) -> None:
        key = (self._skin.id, self._accent_hex)
        if self._tex_key == key and self._tex_surface is not None:
            return
        self._tex_surface, self._tex_rgb = bake_equirectangular_texture(
            self._skin, self._accent_hex, width=1024, height=512
        )
        self._tex_key = key

    def _render_sphere_numpy(self, box_size: int, radius: float) -> cairo.ImageSurface | None:
        if np is None or self._tex_rgb is None:
            return None
        fast_moving = (
            self._dragging
            or self._fly_start is not None
            or abs(self._vel_lon) > 0.15
            or abs(self._vel_lat) > 0.15
        )
        idle_spin = self._is_idle_rotating()
        hi_dpi = max(1, min(2, int(self.get_scale_factor())))
        if fast_moving:
            render_size = max(64, box_size // 2)
            render_r = radius * 0.5
        elif idle_spin:
            # Crisp native-density render during slow idle spin without heavy HiDPI cost
            render_size = max(64, min(880, box_size))
            render_r = radius * (render_size / float(box_size))
        else:
            render_size = max(64, min(1400, box_size * hi_dpi))
            render_r = radius * (render_size / float(box_size))

        sun_minute = int(time.time() // 120) if self._day_night else 0
        cache_key = (
            round(self.camera.center_lat, 1 if fast_moving else 2),
            round(self.camera.center_lon, 1 if fast_moving else 2),
            round(render_r, 1),
            render_size,
            self._skin.id,
            self._accent_hex,
            self._is_dark,
            self._day_night,
            sun_minute,
        )
        if self._sphere_key == cache_key and self._sphere_surface is not None:
            return self._sphere_surface

        halo_rgb = hex_to_rgb(self._skin.globe_halo)
        acc_rgb = hex_to_rgb(self._accent_hex)
        mixed_halo = (
            halo_rgb[0] * 0.55 + acc_rgb[0] * 0.45,
            halo_rgb[1] * 0.55 + acc_rgb[1] * 0.45,
            halo_rgb[2] * 0.55 + acc_rgb[2] * 0.45,
        )

        slot = "_lookup_drag" if fast_moving else "_lookup_full"
        lut: _SphereLookup | None = getattr(self, slot)
        if lut is None or lut.size != render_size or abs(lut.radius - render_r) > 0.6 or lut.is_dark != self._is_dark:
            lut = _SphereLookup(render_size, render_r, self._is_dark, mixed_halo)
            setattr(self, slot, lut)

        clon = self.camera.center_lon * DEG2RAD
        clat = self.camera.center_lat * DEG2RAD
        cos_lo, sin_lo = math.cos(clon), math.sin(clon)
        cos_la, sin_la = math.cos(clat), math.sin(clat)

        # Inverse rotate camera-space disk points back to world unit sphere
        y1 = lut.py * cos_la + lut.pz * sin_la
        z1 = -lut.py * sin_la + lut.pz * cos_la
        x0 = lut.px * cos_lo + z1 * sin_lo
        z0 = -lut.px * sin_lo + z1 * cos_lo

        tex_h, tex_w, _ = self._tex_rgb.shape
        lat = np.arcsin(np.clip(y1, -1.0, 1.0))
        lon = np.arctan2(x0, z0)
        u = ((lon * (0.5 / math.pi) + 0.5) * tex_w).astype(np.int32) % tex_w
        v = np.clip(((0.5 - lat * (1.0 / math.pi)) * tex_h).astype(np.int32), 0, tex_h - 1)

        # Sample BGR normalized float32 from prebaked equirectangular texture
        bgr = self._tex_rgb[v, u]
        diff = lut.diffuse[:, None]
        spec = lut.spec[:, None]
        rim = lut.rim[:, None]
        rim_bgr = np.array([mixed_halo[2], mixed_halo[1], mixed_halo[0]], dtype=np.float32)

        if self._day_night:
            sx, sy, sz = subsolar_vector()
            sun_dot = x0 * sx + y1 * sy + z0 * sz
            # Smooth solar terminator: day (1.0), twilight band around 0, night (~0.40 dark / 0.52 light)
            night_floor = 0.38 if self._is_dark else 0.50
            day_t = np.clip((sun_dot + 0.14) / 0.28, 0.0, 1.0)
            day_smooth = day_t * day_t * (3.0 - 2.0 * day_t)
            solar_factor = (night_floor + (1.08 - night_floor) * day_smooth)[:, None]
            twilight = np.exp(-((sun_dot * 6.5) ** 2))[:, None] * (0.13 if self._is_dark else 0.09)
            twilight_bgr = np.array([0.28, 0.55, 0.96], dtype=np.float32)
            shaded = np.clip(bgr * diff * solar_factor + spec * (0.35 + 0.65 * day_smooth[:, None]) + twilight * twilight_bgr + rim * rim_bgr, 0.0, 1.0)
        else:
            shaded = np.clip(bgr * diff + spec + rim * rim_bgr, 0.0, 1.0)
        ea = lut.edge_alpha[:, None]
        # Premultiplied BGRA
        out_bgr = (shaded * ea * 255.0).astype(np.uint8)
        out_a = (lut.edge_alpha * 255.0).astype(np.uint8)

        bgra = lut.bgra
        bgra.fill(0)
        # Paint static atmospheric outer halo first
        bgra[lut.idx_halo, 0] = lut.halo_b
        bgra[lut.idx_halo, 1] = lut.halo_g
        bgra[lut.idx_halo, 2] = lut.halo_r
        bgra[lut.idx_halo, 3] = lut.halo_a_u8
        # Blend sphere disk on top of halo along anti-aliased edge
        bgra[lut.idx_inside, 0] = out_bgr[:, 0]
        bgra[lut.idx_inside, 1] = out_bgr[:, 1]
        bgra[lut.idx_inside, 2] = out_bgr[:, 2]
        bgra[lut.idx_inside, 3] = out_a

        surf = cairo.ImageSurface.create_for_data(
            memoryview(bgra),
            cairo.FORMAT_ARGB32,
            render_size,
            render_size,
            render_size * 4,
        )
        # Copy into a standalone Cairo surface so buffer reuse never corrupts active draws
        copy = cairo.ImageSurface(cairo.FORMAT_ARGB32, render_size, render_size)
        ccr = cairo.Context(copy)
        ccr.set_source_surface(surf, 0, 0)
        ccr.paint()
        self._sphere_surface = copy
        self._sphere_key = cache_key
        return copy

    def _draw_fallback_vector_globe(self, cr: cairo.Context, cx: float, cy: float, r: float) -> None:
        """Pure-Cairo orthographic vector globe fallback if numpy is unavailable."""
        ocean_p = hex_to_rgb(self._skin.globe_ocean_pole)
        ocean_e = hex_to_rgb(self._skin.globe_ocean_eq)
        land_c = hex_to_rgb(self._skin.globe_land_top)
        border_c = hex_to_rgb(self._skin.globe_border)

        # Halo
        halo_pat = cairo.RadialGradient(cx, cy, r * 0.96, cx, cy, r * 1.15)
        hr, hg, hb = hex_to_rgb(self._skin.globe_halo)
        halo_pat.add_color_stop_rgba(0.0, hr, hg, hb, 0.35)
        halo_pat.add_color_stop_rgba(1.0, hr, hg, hb, 0.0)
        cr.set_source(halo_pat)
        cr.arc(cx, cy, r * 1.15, 0, 2 * math.pi)
        cr.fill()

        # Sphere ocean fill
        pat = cairo.RadialGradient(cx - r * 0.28, cy - r * 0.28, r * 0.1, cx, cy, r)
        pat.add_color_stop_rgb(0.0, *ocean_e)
        pat.add_color_stop_rgb(1.0, *ocean_p)
        cr.save()
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.set_source(pat)
        cr.fill_preserve()
        cr.clip()

        geom = load_world_geometry()
        cr.set_source_rgb(*land_c)
        for ring in geom.land_rings:
            started = False
            for lon, lat in ring:
                pt = self.camera.project(lat, lon, cx, cy, r)
                if pt is None:
                    started = False
                    continue
                if not started:
                    cr.move_to(pt[0], pt[1])
                    started = True
                else:
                    cr.line_to(pt[0], pt[1])
            if started:
                cr.close_path()
        cr.fill()

        cr.set_source_rgba(border_c[0], border_c[1], border_c[2], 0.5)
        cr.set_line_width(0.8)
        for ring in geom.border_rings:
            started = False
            for lon, lat in ring:
                pt = self.camera.project(lat, lon, cx, cy, r)
                if pt is None:
                    started = False
                    continue
                if not started:
                    cr.move_to(pt[0], pt[1])
                    started = True
                else:
                    cr.line_to(pt[0], pt[1])
        cr.stroke()
        cr.restore()

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        if width <= 2 or height <= 2:
            return
        cr.rectangle(0, 0, width, height)
        cr.clip()

        cx = width * 0.5
        cy = height * 0.5
        r = self.camera.radius(width, height)

        self._ensure_texture()
        box = int(min(max(width, height), math.ceil(r * 2.38)))
        if np is not None and self._tex_rgb is not None and box >= 64:
            surf = self._render_sphere_numpy(box, r)
            if surf is not None:
                cr.save()
                scale = box / float(surf.get_width())
                cr.translate(cx - box * 0.5, cy - box * 0.5)
                cr.scale(scale, scale)
                cr.set_source_surface(surf, 0, 0)
                cr.get_source().set_filter(cairo.FILTER_BILINEAR)
                cr.paint()
                cr.restore()
        else:
            self._draw_fallback_vector_globe(cr, cx, cy, r)

        # Draw station clusters
        self._rebuild_clusters()
        accent_rgb = hex_to_rgb(self._accent_hex)
        beacon_rgb = (0.20, 0.83, 0.60) if self._is_dark else (0.02, 0.59, 0.41)
        active_uuid = self._active_station.uuid if self._active_station else None

        for cl in self._clusters:
            pt = self.camera.project(cl.lat, cl.lon, cx, cy, r)
            if pt is None:
                continue
            sx, sy, depth = pt
            is_hov = cl is self._hovered_cluster
            is_sel = self._is_cluster_selected(cl)
            has_active = active_uuid is not None and any(s.uuid == active_uuid for s in cl.stations)
            color = accent_rgb if (is_sel or has_active) else beacon_rgb

            glow_weight = min(1.0, math.log1p(cl.count) / 4.2)
            dot_r = 2.8 + glow_weight * 4.4 + (1.8 if (is_hov or is_sel) else 0.0)
            limb_alpha = max(0.28, min(1.0, depth / 0.25))

            # Soft glow halo
            halo_r = dot_r * (3.1 if (is_hov or is_sel) else 2.5)
            pat = cairo.RadialGradient(sx, sy, dot_r * 0.2, sx, sy, halo_r)
            pat.add_color_stop_rgba(0.0, color[0], color[1], color[2], 0.48 * limb_alpha)
            pat.add_color_stop_rgba(1.0, color[0], color[1], color[2], 0.0)
            cr.set_source(pat)
            cr.arc(sx, sy, halo_r, 0, 2 * math.pi)
            cr.fill()

            # Solid core
            cr.set_source_rgba(color[0], color[1], color[2], 0.94 * limb_alpha)
            cr.arc(sx, sy, dot_r, 0, 2 * math.pi)
            cr.fill()

            # White hot-spot for multi-station clusters or hovered
            if cl.count >= 4 or is_hov or is_sel:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.9 * limb_alpha)
                cr.arc(sx, sy, dot_r * 0.40, 0, 2 * math.pi)
                cr.fill()

            if is_hov or is_sel:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.92)
                cr.set_line_width(1.6)
                cr.arc(sx, sy, dot_r + 3.0, 0, 2 * math.pi)
                cr.stroke()

        # Active broadcast beacon + staggered expanding radar pulse rings
        if self._active_station and self._active_station.has_geo:
            apt = self.camera.project(
                self._active_station.lat or 0.0,
                self._active_station.lon or 0.0,
                cx,
                cy,
                r,
            )
            if apt is not None:
                ax, ay, _az = apt
                if self._is_playing:
                    for offset in (0.0, 0.5):
                        phase = (self._pulse_phase + offset) % 1.0
                        pr = 7.0 + phase * 26.0
                        pa = (1.0 - phase) * 0.72
                        cr.set_source_rgba(accent_rgb[0], accent_rgb[1], accent_rgb[2], pa)
                        cr.set_line_width(2.0 - phase * 1.0)
                        cr.arc(ax, ay, pr, 0, 2 * math.pi)
                        cr.stroke()
                cr.set_source_rgba(accent_rgb[0], accent_rgb[1], accent_rgb[2], 0.98)
                cr.arc(ax, ay, 6.2, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.96)
                cr.arc(ax, ay, 2.8, 0, 2 * math.pi)
                cr.fill()

        # Hover tooltip
        if self._hovered_cluster is not None:
            self._draw_tooltip(cr, width, height, self._hovered_cluster, self._hover_pos)

    def _draw_tooltip(
        self,
        cr: cairo.Context,
        width: int,
        height: int,
        cl: StationCluster,
        pos: tuple[float, float],
    ) -> None:
        primary = cl.primary
        title = primary.display_name
        if cl.count == 1:
            sub = primary.location_label or primary.quality_label
        else:
            sub = _("{0} stations · {1}").format(cl.count, primary.location_label or primary.country)

        pad_x, pad_y = 10.0, 7.0
        max_text_w = 260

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

        box_w = min(290.0, max(tw1, tw2) + pad_x * 2)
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
        cr.set_source_rgba(acc[0], acc[1], acc[2], 0.55)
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
