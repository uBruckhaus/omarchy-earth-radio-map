"""Colorful animated Cairo background canvas for WidgetPlayerView."""

from __future__ import annotations

import math
import time

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from radio.stores import VALID_WIDGET_BACKGROUNDS, VALID_WIDGET_BG_COLORS
from radio.world_data import hex_to_rgb


PALETTES_HEX: dict[str, tuple[str, ...]] = {
    "rainbow": ("#00e5ff", "#ff2e93", "#ffd60a", "#9d4edd", "#2ce868"),
    "neon_pop": ("#ff2e93", "#00f5d4", "#fee440", "#9b5de5", "#ff6b6b"),
    "sunset": ("#ff5e62", "#ff9966", "#d946ef", "#facc15", "#fb7185"),
    "ocean": ("#00d2ff", "#3a7bd5", "#2ce8a2", "#7b61ff", "#38bdf8"),
    "candy": ("#ff6ec7", "#5ce1e6", "#c084fc", "#ffae70", "#f472b6"),
    "cyber": ("#39ff14", "#00f0ff", "#ff10f0", "#6366f1", "#facc15"),
}


def _gtk_animations_enabled() -> bool:
    try:
        settings = Gtk.Settings.get_default()
        if settings is None:
            return True
        return bool(settings.get_property("gtk-enable-animations"))
    except Exception:
        return True


class WidgetBackgroundCanvas(Gtk.DrawingArea):
    """Colorful, ~30fps Cairo background skin behind WidgetPlayerView controls."""

    _TICK_INTERVAL = 1.0 / 30.0

    def __init__(
        self,
        *,
        style: str = "none",
        color_palette: str = "rainbow",
        animations_enabled: bool = True,
        accent: str = "#3584e4",
        bg: str = "#161924",
        fg: str = "#e5eaf5",
        green: str = "#34d399",
    ) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_can_target(False)
        self.set_draw_func(self._on_draw)

        self._style = style if style in VALID_WIDGET_BACKGROUNDS else "none"
        self._color_palette = color_palette if color_palette in VALID_WIDGET_BG_COLORS else "rainbow"
        self._animations_setting = bool(animations_enabled)
        self._visible_win = True
        self._accent_rgb = hex_to_rgb(accent)
        self._bg_rgb = hex_to_rgb(bg)
        self._fg_rgb = hex_to_rgb(fg)
        self._green_rgb = hex_to_rgb(green)

        self._tick_id = 0
        self._last_tick = 0.0
        self._phase = 0.0

        self.connect("realize", lambda _w: self._sync_tick())
        self.connect("unrealize", lambda _w: self._stop_tick())
        self.connect("notify::visible", lambda *_a: self._sync_tick())

    @property
    def style(self) -> str:
        return self._style

    @property
    def color_palette(self) -> str:
        return self._color_palette

    @property
    def is_ticking(self) -> bool:
        return self._tick_id != 0

    def set_style(self, style: str) -> None:
        norm = style if style in VALID_WIDGET_BACKGROUNDS else "none"
        if norm == self._style:
            return
        self._style = norm
        self._sync_tick()
        self.queue_draw()

    def set_color_palette(self, palette: str) -> None:
        norm = palette if palette in VALID_WIDGET_BG_COLORS else "rainbow"
        if norm == self._color_palette:
            return
        self._color_palette = norm
        self.queue_draw()

    def set_colors(
        self,
        *,
        accent: str,
        bg: str = "#161924",
        fg: str = "#e5eaf5",
        green: str = "#34d399",
    ) -> None:
        self._accent_rgb = hex_to_rgb(accent)
        self._bg_rgb = hex_to_rgb(bg)
        self._fg_rgb = hex_to_rgb(fg)
        self._green_rgb = hex_to_rgb(green)
        self.queue_draw()

    def set_animations_enabled(self, enabled: bool) -> None:
        self._animations_setting = bool(enabled)
        self._sync_tick()
        self.queue_draw()

    def set_window_visible(self, visible: bool) -> None:
        self._visible_win = bool(visible)
        self._sync_tick()

    def _palette_rgb(self) -> list[tuple[float, float, float]]:
        if self._color_palette == "theme":
            return [self._accent_rgb, self._green_rgb, self._fg_rgb, self._accent_rgb, self._green_rgb]
        hexes = PALETTES_HEX.get(self._color_palette, PALETTES_HEX["rainbow"])
        return [hex_to_rgb(h) for h in hexes]

    def _want_tick(self) -> bool:
        return (
            self._style != "none"
            and self._animations_setting
            and _gtk_animations_enabled()
            and self._visible_win
            and self.get_visible()
            and self.get_realized()
        )

    def _stop_tick(self) -> None:
        if self._tick_id != 0:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _sync_tick(self) -> None:
        if self._want_tick():
            if self._tick_id == 0:
                self._last_tick = 0.0
                self._tick_id = self.add_tick_callback(self._on_tick)
        else:
            self._stop_tick()

    def _on_tick(self, _widget, _clock) -> bool:
        if not self._want_tick():
            self._tick_id = 0
            return False
        now = time.monotonic()
        if now - self._last_tick < self._TICK_INTERVAL:
            return True
        self._last_tick = now
        self._phase = now
        self.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        if width <= 0 or height <= 0 or self._style == "none":
            return
        t = self._phase if (self._animations_setting and _gtk_animations_enabled()) else 0.0
        pal = self._palette_rgb()
        style = self._style
        if style == "aurora":
            self._draw_aurora(cr, width, height, t, pal)
        elif style == "mesh":
            self._draw_mesh(cr, width, height, t, pal)
        elif style == "synthwave_grid":
            self._draw_synthwave_grid(cr, width, height, t, pal)
        elif style == "crt_wave":
            self._draw_crt_wave(cr, width, height, t, pal)
        elif style == "rain":
            self._draw_rain(cr, width, height, t, pal)
        elif style == "vinyl_waves":
            self._draw_vinyl_waves(cr, width, height, t, pal)
        elif style == "confetti_bubbles":
            self._draw_confetti_bubbles(cr, width, height, t, pal)
        elif style == "starfield_warp":
            self._draw_starfield_warp(cr, width, height, t, pal)
        elif style == "prism_bars":
            self._draw_prism_bars(cr, width, height, t, pal)

    def _draw_aurora(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        for idx in range(4):
            r1, g1, b1 = pal[idx % len(pal)]
            r2, g2, b2 = pal[(idx + 1) % len(pal)]
            freq = 0.35 + idx * 0.1
            amp = 0.14 + (idx % 2) * 0.05
            pat = cairo.LinearGradient(0, 0, w, h)
            shift = max(0.08, min(0.92, 0.5 + 0.3 * math.sin(t * freq + idx * 1.4)))
            pat.add_color_stop_rgba(0.0, r1, g1, b1, 0.04)
            pat.add_color_stop_rgba(shift, r1, g1, b1, 0.26)
            pat.add_color_stop_rgba(1.0, r2, g2, b2, 0.10)
            cr.set_source(pat)
            cr.move_to(0, h * (0.22 + idx * 0.19))
            steps = 12
            for i in range(steps + 1):
                x = (w * i) / steps
                y = h * (0.24 + idx * 0.18 + amp * math.sin(t * freq + i * 0.65 + idx))
                cr.line_to(x, y)
            cr.line_to(w, h)
            cr.line_to(0, h)
            cr.close_path()
            cr.fill()

    def _draw_mesh(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        orbs = (
            (0.22 + 0.16 * math.sin(t * 0.4), 0.28 + 0.14 * math.cos(t * 0.3), pal[0], 0.30),
            (0.78 + 0.14 * math.cos(t * 0.35), 0.32 + 0.15 * math.sin(t * 0.45), pal[1], 0.28),
            (0.50 + 0.18 * math.sin(t * 0.25), 0.78 + 0.12 * math.cos(t * 0.5), pal[2], 0.24),
            (0.24 + 0.14 * math.cos(t * 0.33), 0.74 + 0.12 * math.sin(t * 0.28), pal[3], 0.24),
        )
        radius = max(w, h) * 0.58
        for ox, oy, (r, g, b), alpha in orbs:
            cx, cy = w * ox, h * oy
            pat = cairo.RadialGradient(cx, cy, 4.0, cx, cy, radius)
            pat.add_color_stop_rgba(0.0, r, g, b, alpha)
            pat.add_color_stop_rgba(1.0, r, g, b, 0.0)
            cr.set_source(pat)
            cr.paint()

    def _draw_synthwave_grid(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        c0 = pal[0]
        c1 = pal[1]
        c2 = pal[2]
        horizon = h * 0.48
        # Sun
        sun_r = min(w, h) * 0.24
        sun_pat = cairo.LinearGradient(0, horizon - sun_r * 1.3, 0, horizon)
        sun_pat.add_color_stop_rgba(0.0, c2[0], c2[1], c2[2], 0.38)
        sun_pat.add_color_stop_rgba(1.0, c1[0], c1[1], c1[2], 0.24)
        cr.set_source(sun_pat)
        cr.arc(w * 0.5, horizon - sun_r * 0.25, sun_r, 0, 2 * math.pi)
        cr.fill()

        glow = cairo.LinearGradient(0, horizon - 28, 0, horizon + 36)
        glow.add_color_stop_rgba(0.0, c1[0], c1[1], c1[2], 0.0)
        glow.add_color_stop_rgba(0.5, c1[0], c1[1], c1[2], 0.26)
        glow.add_color_stop_rgba(1.0, c0[0], c0[1], c0[2], 0.0)
        cr.set_source(glow)
        cr.rectangle(0, max(0.0, horizon - 28), w, 64)
        cr.fill()

        cr.set_line_width(1.2)
        cr.set_source_rgba(c0[0], c0[1], c0[2], 0.28)
        vx = w * 0.5
        for i in range(-10, 11):
            cr.move_to(vx + i * (w * 0.025), horizon)
            cr.line_to(vx + i * (w * 0.14), h)
            cr.stroke()

        scroll = (t * 0.45) % 1.0
        rows = 8
        cr.set_source_rgba(c1[0], c1[1], c1[2], 0.26)
        for i in range(rows):
            frac = (i + scroll) / rows
            y = horizon + (h - horizon) * (frac * frac)
            cr.move_to(0, y)
            cr.line_to(w, y)
            cr.stroke()

    def _draw_crt_wave(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        fr, fg, fb = self._fg_rgb
        cr.set_source_rgba(fr, fg, fb, 0.04)
        cr.set_line_width(1.0)
        for y in range(2, h, 4):
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.stroke()

        steps = max(24, w // 8)
        for w_idx in range(3):
            r, g, b = pal[w_idx % len(pal)]
            cr.set_source_rgba(r, g, b, 0.34 if w_idx == 0 else 0.24)
            cr.set_line_width(2.2 if w_idx == 0 else 1.5)
            mid = h * (0.48 + (w_idx - 1) * 0.08)
            amp = min(32.0, h * 0.18)
            for i in range(steps + 1):
                x = (w * i) / steps
                y = mid + amp * math.sin(i * (0.30 + w_idx * 0.08) - t * (2.4 - w_idx * 0.4) + w_idx)
                if i == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()

    def _draw_rain(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        cr.set_line_width(1.7)
        drops = 26
        for i in range(drops):
            seed = (i * 0.6180339) % 1.0
            speed = 0.35 + (i % 4) * 0.12
            prog = (seed + t * speed) % 1.0
            x = ((i + 0.5) / drops) * w + prog * 18.0
            y = prog * (h + 40.0) - 20.0
            r, g, b = pal[i % len(pal)]
            cr.set_source_rgba(r, g, b, 0.30)
            cr.move_to(x, y)
            cr.line_to(x - 4.0, y + 18.0)
            cr.stroke()

    def _draw_vinyl_waves(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        cx, cy = w * 0.78, h * 0.54
        max_r = math.hypot(w, h) * 0.52
        rings = 8
        cr.set_line_width(1.7)
        for i in range(1, rings + 1):
            pulse = 1.0 + 0.035 * math.sin(t * 1.8 + i * 0.9)
            rad = (max_r * i / rings) * pulse
            r, g, b = pal[i % len(pal)]
            cr.set_source_rgba(r, g, b, 0.26)
            cr.arc(cx, cy, rad, 0, 2 * math.pi)
            cr.stroke()

    def _draw_confetti_bubbles(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        count = 18
        for i in range(count):
            sx = ((i * 53 + 11) % 97) / 97.0
            sy = ((i * 29 + 7) % 89) / 89.0
            speed = 0.08 + (i % 3) * 0.04
            prog = (sy + t * speed) % 1.0
            cy = (1.12 - prog * 1.24) * h
            cx = sx * w + math.sin(t * 0.9 + i * 1.3) * 12.0
            rad = 7.0 + (i % 5) * 4.5
            r, g, b = pal[i % len(pal)]
            pat = cairo.RadialGradient(cx - rad * 0.3, cy - rad * 0.3, 1.0, cx, cy, rad)
            pat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.28)
            pat.add_color_stop_rgba(0.55, r, g, b, 0.28)
            pat.add_color_stop_rgba(1.0, r, g, b, 0.08)
            cr.set_source(pat)
            cr.arc(cx, cy, rad, 0, 2 * math.pi)
            cr.fill()
            cr.set_line_width(1.0)
            cr.set_source_rgba(r, g, b, 0.36)
            cr.arc(cx, cy, rad, 0, 2 * math.pi)
            cr.stroke()

    def _draw_starfield_warp(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        for n in range(2):
            cx = w * (0.25 if n == 0 else 0.78)
            cy = h * (0.32 if n == 0 else 0.72)
            rad = max(w, h) * 0.55
            r, g, b = pal[(n + 2) % len(pal)]
            pat = cairo.RadialGradient(cx, cy, 4.0, cx, cy, rad)
            pat.add_color_stop_rgba(0.0, r, g, b, 0.20)
            pat.add_color_stop_rgba(1.0, r, g, b, 0.0)
            cr.set_source(pat)
            cr.paint()

        for i in range(32):
            sx = ((i * 61 + 17) % 100) / 100.0
            sy = ((i * 37 + 23) % 100) / 100.0
            twinkle = 0.45 + 0.55 * math.sin(t * (1.2 + (i % 3) * 0.5) + i)
            r, g, b = pal[i % len(pal)]
            cr.set_source_rgba(r, g, b, twinkle * 0.65)
            cr.arc(sx * w, sy * h, 2.5 if i % 4 == 0 else 1.5, 0, 2 * math.pi)
            cr.fill()

    def _draw_prism_bars(self, cr: cairo.Context, w: int, h: int, t: float, pal) -> None:
        bars = 14
        gap = max(3.0, w * 0.018)
        bar_w = max(4.0, min(28.0, (w - gap * (bars + 1)) / bars))
        max_h = h * 0.56
        total_w = bars * bar_w + (bars - 1) * gap
        start_x = (w - total_w) * 0.5
        for i in range(bars):
            wave = 0.22 + 0.78 * (0.5 + 0.5 * math.sin(t * 2.2 + i * 0.55))
            bh = max(10.0, max_h * wave)
            x = start_x + i * (bar_w + gap)
            y = h - bh
            r1, g1, b1 = pal[i % len(pal)]
            r2, g2, b2 = pal[(i + 1) % len(pal)]
            pat = cairo.LinearGradient(0, h, 0, y)
            pat.add_color_stop_rgba(0.0, r1, g1, b1, 0.34)
            pat.add_color_stop_rgba(1.0, r2, g2, b2, 0.14)
            cr.set_source(pat)
            cr.rectangle(x, y, bar_w, bh)
            cr.fill()
