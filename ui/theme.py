"""Live Omarchy CSS theme engine with WCAG contrast helpers for Earth Radio Map."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

import corners
from palette import ThemePalette


def _parse_hex(hex_color: str) -> tuple[int, int, int]:
    h = (hex_color or "#888888").strip().lstrip("#")
    if len(h) != 6:
        return (128, 128, 128)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return (128, 128, 128)


def _to_hex(r: float, g: float, b: float) -> str:
    return "#{:02x}{:02x}{:02x}".format(
        max(0, min(255, int(round(r)))),
        max(0, min(255, int(round(g)))),
        max(0, min(255, int(round(b)))),
    )


def luminance(hex_color: str) -> float:
    r, g, b = (c / 255.0 for c in _parse_hex(hex_color))
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def is_dark_color(hex_color: str) -> bool:
    return luminance(hex_color) < 0.32


def blend_hex(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = _parse_hex(c1)
    r2, g2, b2 = _parse_hex(c2)
    return _to_hex(r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t)


def on_color(bg_hex: str) -> str:
    return "#10131a" if luminance(bg_hex) > 0.36 else "#f8fafc"


def rgba_css(hex_color: str, alpha: float) -> str:
    r, g, b = _parse_hex(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.3f})"


class ThemeManager:
    def __init__(self, appearance: str = "system", corners_mode: str = "windows") -> None:
        self.palette = ThemePalette()
        self.appearance = appearance
        self.corners_mode = corners_mode
        self._provider = Gtk.CssProvider()
        self._listeners: list[Callable[[], None]] = []
        self._window_rounding = corners.query_hyprland_rounding()
        self._installed = False

    @property
    def colors(self) -> dict[str, str]:
        base = dict(self.palette.colors)
        if self.appearance == "light" and is_dark_color(base["background"]):
            base["background"] = "#f4f6fa"
            base["foreground"] = "#1c2432"
            base["muted"] = "#5b677a"
            base["selection"] = "#dde5f0"
        elif self.appearance == "dark" and not is_dark_color(base["background"]):
            base["background"] = "#161924"
            base["foreground"] = "#e5eaf5"
            base["muted"] = "#8d99ae"
            base["selection"] = "#293045"
        return base

    @property
    def is_dark(self) -> bool:
        return is_dark_color(self.colors["background"])

    @property
    def accent(self) -> str:
        return self.colors["accent"]

    @property
    def green(self) -> str:
        return self.colors["green"]

    def add_listener(self, cb: Callable[[], None]) -> None:
        if cb not in self._listeners:
            self._listeners.append(cb)

    def set_appearance(self, appearance: str) -> None:
        self.appearance = appearance
        self.apply(force=True)

    def set_corners(self, mode: str) -> None:
        self.corners_mode = mode
        self._window_rounding = corners.query_hyprland_rounding()
        self.apply(force=True)

    def poll_reload(self) -> bool:
        changed = self.palette.reload()
        new_r = corners.query_hyprland_rounding()
        if new_r != self._window_rounding:
            self._window_rounding = new_r
            changed = True
        if changed:
            self.apply(force=True)
        return changed

    def apply(self, *, force: bool = False) -> None:
        c = self.colors
        bg = c["background"]
        fg = c["foreground"]
        accent = c["accent"]
        green = c["green"]
        red = c["red"]
        muted = c["muted"]
        dark = is_dark_color(bg)

        surface = blend_hex(bg, fg, 0.05 if dark else 0.03)
        surface_alt = blend_hex(bg, fg, 0.09 if dark else 0.06)
        border = rgba_css(fg, 0.14 if dark else 0.16)
        border_strong = rgba_css(fg, 0.24 if dark else 0.26)
        accent_fg = on_color(accent)
        accent_soft = rgba_css(accent, 0.20 if dark else 0.16)
        green_soft = rgba_css(green, 0.20)
        hud_bg = rgba_css(bg, 0.86 if dark else 0.90)

        r_card = corners.radius(self.corners_mode, self._window_rounding)
        r_ctrl = corners.control(r_card)
        r_small = corners.small(r_card)
        r_pill = corners.pill(r_card)

        css = f"""
        window.erm-window {{
            background-color: {bg};
            color: {fg};
        }}
        .erm-topbar {{
            background-color: {surface};
            border-bottom: 1px solid {border};
            padding: 8px 12px;
        }}
        .erm-title {{
            font-size: 14px;
            font-weight: 700;
            color: {fg};
        }}
        .erm-subtitle {{
            font-size: 11px;
            color: {muted};
        }}
        .erm-tabs-bar {{
            background-color: {surface};
            border-bottom: 1px solid {border};
            padding: 5px 12px;
        }}
        .erm-tab-btn {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: {r_pill}px;
            padding: 4px 11px;
            font-size: 12px;
            font-weight: 600;
            min-height: 26px;
        }}
        .erm-tab-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
        }}
        .erm-tab-btn.active {{
            background-color: {accent};
            color: {accent_fg};
            border-color: {accent};
        }}
        .erm-cat-bar {{
            background-color: {bg};
            border-bottom: 1px solid {border};
            padding: 4px 12px;
        }}
        .erm-chip {{
            background-color: {surface};
            color: {muted};
            border: 1px solid {border};
            border-radius: {r_pill}px;
            padding: 2px 9px;
            font-size: 11px;
            font-weight: 500;
            min-height: 22px;
        }}
        .erm-chip:hover {{
            color: {fg};
            border-color: {border_strong};
        }}
        .erm-chip.active {{
            background-color: {accent_soft};
            color: {accent};
            border-color: {accent};
            font-weight: 600;
        }}
        .erm-skin-bar {{
            background-color: {hud_bg};
            border: 1px solid {border_strong};
            border-radius: {r_pill}px;
            padding: 3px 5px;
        }}
        .erm-skin-btn {{
            background: transparent;
            color: {muted};
            border: none;
            border-radius: {r_pill}px;
            padding: 2px 9px;
            font-size: 11px;
            font-weight: 600;
            min-height: 22px;
        }}
        .erm-skin-btn:hover {{
            color: {fg};
            background-color: {surface_alt};
        }}
        .erm-skin-btn.active {{
            background-color: {accent};
            color: {accent_fg};
        }}
        .erm-hud-pill {{
            background-color: {hud_bg};
            border: 1px solid {border_strong};
            border-radius: {r_pill}px;
            padding: 4px 10px;
            font-size: 11px;
            color: {fg};
        }}
        .erm-hud-btn {{
            background-color: {hud_bg};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_ctrl}px;
            min-width: 30px;
            min-height: 30px;
            padding: 2px 7px;
            font-size: 13px;
            font-weight: 600;
        }}
        .erm-hud-btn:hover {{
            border-color: {accent};
            color: {accent};
        }}
        .erm-hud-btn.active {{
            background-color: {accent};
            color: {accent_fg};
            border-color: {accent};
        }}
        .erm-sidebar {{
            background-color: {surface};
        }}
        .erm-drawer {{
            background-color: {surface};
        }}
        /* Column dividers: a 1px line with a wider invisible grab area */
        paned.erm-columns > separator {{
            min-width: 1px;
            margin: 0 -4px;
            padding: 0 4px;
            border: none;
            box-shadow: none;
            background-color: transparent;
            background-image: image({border});
            background-size: 1px 100%;
            background-repeat: no-repeat;
            background-position: center;
        }}
        paned.erm-columns > separator:hover {{
            background-image: image({accent});
            background-size: 2px 100%;
        }}
        .erm-collapse-btn {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            padding: 0 6px;
            min-width: 20px;
            min-height: 20px;
        }}
        .erm-collapse-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border};
        }}
        .erm-section-title {{
            font-size: 11px;
            font-weight: 700;
            letter-spacing: 0.8px;
            color: {muted};
        }}
        .erm-search {{
            background-color: {bg};
            color: {fg};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
            padding: 3px 8px;
            min-height: 28px;
            font-size: 12px;
        }}
        .erm-search:focus-within {{
            border-color: {accent};
        }}
        .erm-btn {{
            background-color: {surface_alt};
            color: {fg};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
            padding: 4px 10px;
            font-size: 12px;
            min-height: 28px;
        }}
        .erm-btn:hover {{
            border-color: {accent};
            color: {accent};
        }}
        .erm-btn.accent {{
            background-color: {accent};
            color: {accent_fg};
            border-color: {accent};
            font-weight: 600;
        }}
        .erm-btn.playing {{
            background-color: {green_soft};
            color: {green};
            border-color: {green};
            font-weight: 600;
        }}
        .erm-icon-btn {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            padding: 3px 7px;
            min-width: 28px;
            min-height: 28px;
        }}
        .erm-icon-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border};
        }}
        .erm-icon-btn.active {{
            color: {accent};
            border-color: {accent};
            background-color: {accent_soft};
        }}
        .erm-row {{
            padding: 7px 10px;
            border-radius: {r_ctrl}px;
            margin: 1px 6px;
        }}
        .erm-row:hover {{
            background-color: {surface_alt};
        }}
        .erm-row.active {{
            background-color: {accent_soft};
            border: 1px solid {accent};
        }}
        .erm-station-name {{
            font-size: 12.5px;
            font-weight: 600;
            color: {fg};
        }}
        .erm-station-meta {{
            font-size: 11px;
            color: {muted};
        }}
        .erm-slot-badge {{
            background-color: {surface_alt};
            color: {accent};
            border: 1px solid {border};
            border-radius: {r_small}px;
            padding: 1px 5px;
            font-size: 10px;
            font-weight: 700;
            min-width: 18px;
        }}
        .erm-tag-badge {{
            background-color: {bg};
            color: {muted};
            border: 1px solid {border};
            border-radius: {r_small}px;
            padding: 1px 5px;
            font-size: 10px;
        }}
        .erm-now-bar {{
            background-color: {surface};
            border-top: 1px solid {border};
            padding: 8px 14px;
        }}
        .erm-live-dot {{
            color: {green};
            font-weight: 700;
            font-size: 11px;
        }}
        .erm-err-text {{
            color: {red};
            font-size: 11px;
        }}
        .erm-card {{
            background-color: {surface};
            border: 1px solid {border};
            border-radius: {r_card}px;
            padding: 14px 16px;
        }}
        .erm-attribution {{
            background-color: {hud_bg};
            color: {muted};
            border-radius: {r_small}px;
            padding: 2px 7px;
            font-size: 10px;
        }}
        .erm-undo-bar {{
            background-color: {surface_alt};
            border: 1px solid {accent};
            border-radius: {r_ctrl}px;
            padding: 5px 10px;
        }}
        .erm-monogram {{
            background-color: {accent_soft};
            color: {accent};
            border: 1px solid {border};
            border-radius: {r_small}px;
            font-size: 11px;
            font-weight: 700;
            min-width: 28px;
            min-height: 28px;
        }}
        """
        self._provider.load_from_string(css)
        if not self._installed:
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display, self._provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
                self._installed = True
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:
                pass
