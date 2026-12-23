"""Live Omarchy CSS theme engine with WCAG contrast guarantees for Earth Radio Map."""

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


def contrast_ratio(c1: str, c2: str) -> float:
    l1 = luminance(c1)
    l2 = luminance(c2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def is_dark_color(hex_color: str) -> bool:
    return luminance(hex_color) < 0.32


def blend_hex(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = _parse_hex(c1)
    r2, g2, b2 = _parse_hex(c2)
    return _to_hex(r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t)


def ensure_contrast(color_hex: str, bg_hex: str, target_fg: str, min_ratio: float) -> str:
    """Blend `color_hex` toward `target_fg` until WCAG contrast against `bg_hex` >= `min_ratio`."""
    if contrast_ratio(color_hex, bg_hex) >= min_ratio:
        return color_hex
    lo, hi = 0.0, 1.0
    best = target_fg
    for _ in range(14):
        mid = (lo + hi) * 0.5
        cand = blend_hex(color_hex, target_fg, mid)
        if contrast_ratio(cand, bg_hex) >= min_ratio:
            best = cand
            hi = mid
        else:
            lo = mid
    return best


def on_color(bg_hex: str) -> str:
    """Dark or light text, whichever reads better on `bg_hex`."""
    dark_text, light_text = "#10131a", "#f8fafc"
    return dark_text if contrast_ratio(dark_text, bg_hex) >= contrast_ratio(light_text, bg_hex) else light_text


def rgba_css(hex_color: str, alpha: float) -> str:
    r, g, b = _parse_hex(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.3f})"


APP_SKINS: dict[str, dict[str, str]] = {
    "synthwave": {
        "accent": "#ff2e93",
        "border": "#00e5ff",
        "bg": "#130924",
        "surface": "#3a1259",
        "fg": "#f4eaff",
    },
    "cozy": {
        "accent": "#f09a36",
        "border": "#e0822a",
        "bg": "#21150e",
        "surface": "#593012",
        "fg": "#f5e8d6",
    },
    "terminal": {
        "accent": "#2ce868",
        "border": "#22c55e",
        "bg": "#09130b",
        "surface": "#0d381a",
        "fg": "#d2fce0",
    },
    "disco": {
        "accent": "#d946ef",
        "border": "#facc15",
        "bg": "#1c0c2b",
        "surface": "#4c1666",
        "fg": "#f8ecff",
    },
    "zen": {
        "accent": "#52b798",
        "border": "#64c2a4",
        "bg": "#141d1c",
        "surface": "#1e3832",
        "fg": "#e2f0ec",
    },
}


class ThemeManager:
    def __init__(self, appearance: str = "system", corners_mode: str = "windows", app_skin: str = "native") -> None:
        self.palette = ThemePalette()
        self.appearance = appearance
        self.corners_mode = corners_mode
        self.app_skin = app_skin if app_skin in APP_SKINS else "native"
        self._provider = Gtk.CssProvider()
        self._listeners: list[Callable[[], None]] = []
        self._window_rounding = corners.query_hyprland_rounding()
        self._installed = False

    @property
    def colors(self) -> dict[str, str]:
        base = dict(self.palette.colors)
        if self.app_skin in APP_SKINS:
            skin = APP_SKINS[self.app_skin]
            bg = skin["bg"]
            fg = skin["fg"]
            surf = skin["surface"]
            base["background"] = bg
            base["foreground"] = fg
            base["accent"] = skin["accent"]
            base["surface"] = surf
            base["surface_alt"] = blend_hex(bg, surf, 0.72)
            base["border"] = skin["border"]
            base["muted"] = blend_hex(fg, bg, 0.35)
            base["selection"] = blend_hex(surf, skin["accent"], 0.22)
            return base
        if self.appearance == "light" and is_dark_color(base["background"]):
            base["background"] = "#f4f6fa"
            base["foreground"] = "#1c2432"
            base["muted"] = "#4a5568"
            base["selection"] = "#dde5f0"
        elif self.appearance == "dark" and not is_dark_color(base["background"]):
            base["background"] = "#161924"
            base["foreground"] = "#e5eaf5"
            base["muted"] = "#a3b0c4"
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

    def set_app_skin(self, skin: str) -> None:
        self.app_skin = skin if skin in APP_SKINS else "native"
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
        raw_muted = c["muted"]
        dark = is_dark_color(bg)

        surface = c.get("surface") or blend_hex(bg, fg, 0.05 if dark else 0.03)
        surface_alt = c.get("surface_alt") or blend_hex(bg, fg, 0.11 if dark else 0.07)
        surface_raised = blend_hex(surface_alt, fg, 0.08 if dark else 0.06)

        # Guarantee readable contrast on every Omarchy theme (many themes ship a very
        # dark terminal `muted` like #54546D that has < 2.2:1 contrast on dark surfaces).
        dim_base = blend_hex(raw_muted, fg, 0.45)
        text_secondary = ensure_contrast(dim_base, surface_alt, fg, 7.0)
        text_control = ensure_contrast(blend_hex(fg, surface, 0.16), surface_alt, fg, 8.0)
        accent_readable = ensure_contrast(accent, surface_alt, fg, 4.6)
        green_readable = ensure_contrast(green, surface_alt, fg, 4.5)
        red_readable = ensure_contrast(red, surface_alt, fg, 4.5)

        skin_border = c.get("border")
        border = rgba_css(skin_border, 0.55) if skin_border else rgba_css(fg, 0.18 if dark else 0.20)
        border_strong = rgba_css(skin_border, 0.80) if skin_border else rgba_css(fg, 0.30 if dark else 0.32)
        accent_fg = on_color(accent)
        accent_soft = rgba_css(accent, 0.22 if dark else 0.18)
        green_soft = rgba_css(green, 0.22)
        hud_bg = rgba_css(bg, 0.93 if dark else 0.95)

        r_card = corners.radius(self.corners_mode, self._window_rounding)
        r_ctrl = corners.control(r_card)
        r_small = corners.small(r_card)
        r_pill = corners.pill(r_card)

        css = f"""
        window.erm-window {{
            background-color: {bg};
            color: {fg};
        }}
        window.erm-window.erm-overlay-window {{
            background-color: transparent;
        }}
        .erm-overlay-backdrop {{
            background-color: transparent;
        }}
        .erm-overlay-card {{
            background-color: {bg};
            color: {fg};
            border: 1px solid {accent};
            border-radius: {r_card}px;
            box-shadow: 0 12px 32px rgba(0, 0, 0, 0.42);
        }}
        .erm-resize-grip {{
            color: {text_secondary};
            opacity: 0.55;
            padding: 4px;
        }}
        .erm-resize-grip:hover {{
            color: {accent};
            opacity: 1.0;
        }}
        .erm-mini-animated,
        .erm-mini-animated list,
        .erm-mini-animated listview,
        .erm-mini-animated scrolledwindow,
        .erm-mini-animated viewport,
        .erm-mini-animated .erm-sidebar,
        .erm-mini-animated .erm-side-panel,
        .erm-mini-animated .erm-favorites-panel,
        .erm-mini-animated .erm-station-drawer {{
            background-color: transparent;
        }}
        .erm-mini-animated .erm-topbar,
        .erm-mini-animated .erm-explore-bar,
        .erm-mini-animated .erm-now-bar {{
            background-color: {rgba_css(surface, 0.78)};
        }}
        /* GTK themes (e.g. Adwaita) paint button backgrounds as an image, which
           covers our background-color: active buttons then showed accent-coloured
           text on a dark button. Drop the theme image so our colours apply. */
        window.erm-window button,
        popover.background button {{
            background-image: none;
            box-shadow: none;
        }}
        popover.background > contents {{
            background-color: {surface};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_ctrl}px;
            padding: 6px;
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
            font-size: 11.5px;
            color: {text_secondary};
        }}
        .erm-tabs-bar {{
            background-color: {surface};
            border-bottom: 1px solid {border};
            padding: 6px 12px;
        }}
        .erm-tab-btn {{
            background-color: transparent;
            color: {text_control};
            border: 1px solid {border};
            border-radius: {r_pill}px;
            padding: 4px 12px;
            font-size: 12px;
            font-weight: 600;
            min-height: 27px;
        }}
        .erm-tab-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border_strong};
        }}
        .erm-tab-btn.active {{
            background-color: {accent};
            color: {accent_fg};
            border-color: {accent};
        }}
        .erm-nav-rail {{
            background-color: {surface};
            border-right: 1px solid {border};
            padding: 8px 6px;
        }}
        .erm-nav-btn,
        menubutton.erm-nav-btn > button {{
            background-color: transparent;
            color: {text_control};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            padding: 7px 10px;
            font-size: 12.5px;
            font-weight: 600;
            min-height: 34px;
        }}
        .erm-nav-btn:hover,
        menubutton.erm-nav-btn > button:hover {{
            background-color: {surface_alt};
            color: {fg};
        }}
        .erm-nav-btn.active,
        menubutton.erm-nav-btn > button:checked {{
            background-color: {accent};
            color: {accent_fg};
        }}
        menubutton.erm-nav-btn,
        menubutton.erm-icon-btn {{
            background-color: transparent;
            border: none;
            padding: 0px;
        }}
        menubutton.erm-icon-btn > button {{
            background-color: transparent;
            color: {text_control};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            min-width: 30px;
            min-height: 30px;
            padding: 2px 6px;
        }}
        menubutton.erm-icon-btn > button:hover {{
            background-color: {surface_alt};
            color: {fg};
        }}
        .erm-explore-bar {{
            background-color: {surface};
            border-bottom: 1px solid {border};
            padding: 7px 12px;
        }}
        .erm-mode-bar {{
            background-color: {bg};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
            padding: 2px;
        }}
        .erm-mode-btn {{
            background-color: transparent;
            color: {text_control};
            border: none;
            border-radius: {r_small}px;
            padding: 4px 10px;
            font-size: 12px;
            font-weight: 600;
            min-height: 26px;
        }}
        .erm-mode-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
        }}
        .erm-mode-btn.active {{
            background-color: {accent};
            color: {accent_fg};
        }}
        .erm-preview-card {{
            background-color: {hud_bg};
            border: 1px solid {border_strong};
            border-radius: {r_card}px;
            padding: 8px 10px;
        }}
        .erm-row-play-btn {{
            background-color: transparent;
            border: none;
            padding: 2px 4px;
        }}
        .erm-mini-icon-btn {{
            background-color: transparent;
            color: {text_secondary};
            border: none;
            border-radius: {r_small}px;
            padding: 2px 5px;
            min-width: 24px;
            min-height: 24px;
        }}
        .erm-mini-icon-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
        }}
        .erm-station-row {{
            border-radius: {r_ctrl}px;
            padding: 4px 6px;
            border: 1px solid transparent;
        }}
        .erm-station-row:hover {{
            background-color: {surface_alt};
        }}
        .erm-station-row.active {{
            background-color: {accent_soft};
            border-color: {accent};
        }}
        scrolledwindow.erm-strip undershoot.right {{
            background-image: linear-gradient(to left, {surface}, alpha({surface}, 0));
        }}
        scrolledwindow.erm-strip undershoot.left {{
            background-image: linear-gradient(to right, {surface}, alpha({surface}, 0));
        }}
        scrolledwindow.erm-strip-cats undershoot.right {{
            background-image: linear-gradient(to left, {bg}, alpha({bg}, 0));
        }}
        scrolledwindow.erm-strip-cats undershoot.left {{
            background-image: linear-gradient(to right, {bg}, alpha({bg}, 0));
        }}
        .erm-cat-bar {{
            background-color: {bg};
            border-bottom: 1px solid {border};
            padding: 5px 12px;
        }}
        .erm-chip {{
            background-color: {surface};
            color: {text_control};
            border: 1px solid {border};
            border-radius: {r_pill}px;
            padding: 2px 10px;
            font-size: 11.5px;
            font-weight: 500;
            min-height: 24px;
        }}
        .erm-chip:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border_strong};
        }}
        .erm-chip:checked,
        .erm-chip.active {{
            background-color: {accent_soft};
            color: {accent_readable};
            border-color: {accent};
            font-weight: 700;
        }}
        .erm-skin-bar {{
            background-color: {hud_bg};
            border: 1px solid {border_strong};
            border-radius: {r_pill}px;
            padding: 3px 5px;
        }}
        .erm-skin-btn {{
            background: transparent;
            color: {text_control};
            border: none;
            border-radius: {r_pill}px;
            padding: 3px 9px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 24px;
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
            padding: 4px 11px;
            font-size: 11.5px;
            font-weight: 600;
            color: {fg};
        }}
        .erm-hud-btn {{
            background-color: {hud_bg};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_ctrl}px;
            min-width: 30px;
            min-height: 30px;
            padding: 3px 9px;
            font-size: 12px;
            font-weight: 600;
        }}
        .erm-hud-btn:hover {{
            border-color: {accent};
            color: {accent_readable};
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
            background-image: image({border_strong});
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
            color: {text_control};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            padding: 0 6px;
            min-width: 22px;
            min-height: 22px;
            font-size: 13px;
            font-weight: 700;
        }}
        .erm-collapse-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border_strong};
        }}
        .erm-section-title {{
            font-size: 11.5px;
            font-weight: 700;
            letter-spacing: 0.8px;
            color: {text_control};
        }}
        .erm-search {{
            background-color: {bg};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_ctrl}px;
            padding: 3px 9px;
            min-height: 30px;
            font-size: 12.5px;
        }}
        .erm-search text placeholder,
        .erm-search placeholder {{
            color: {text_secondary};
            opacity: 1.0;
        }}
        .erm-search image {{
            color: {text_control};
        }}
        .erm-search:focus-within {{
            border-color: {accent};
        }}
        .erm-btn {{
            background-color: {surface_alt};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_ctrl}px;
            padding: 4px 11px;
            font-size: 12px;
            font-weight: 500;
            min-height: 29px;
        }}
        .erm-btn:hover {{
            border-color: {accent};
            color: {accent_readable};
        }}
        .erm-btn.accent {{
            background-color: {accent};
            color: {accent_fg};
            border-color: {accent};
            font-weight: 600;
        }}
        .erm-btn.playing {{
            background-color: {green_soft};
            color: {green_readable};
            border-color: {green};
            font-weight: 700;
        }}
        .erm-btn.retry {{
            background-color: {rgba_css(red, 0.18)};
            color: {red_readable};
            border-color: {red};
            font-weight: 700;
        }}
        .erm-seg-bar {{
            background-color: {bg};
            border: 1px solid {border_strong};
            border-radius: {r_pill}px;
            padding: 2px;
        }}
        .erm-seg-btn {{
            background: transparent;
            color: {text_control};
            border: none;
            border-radius: {r_pill}px;
            padding: 2px 6px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 22px;
        }}
        .erm-seg-btn:hover {{
            color: {fg};
        }}
        .erm-seg-btn.active {{
            background-color: {accent};
            color: {accent_fg};
        }}
        .erm-toast {{
            background-color: {surface_alt};
            color: {fg};
            border: 1px solid {accent};
            border-radius: {r_pill}px;
            padding: 6px 14px;
            font-size: 12px;
            font-weight: 600;
        }}
        .erm-zoom-pill {{
            background-color: {hud_bg};
            color: {text_control};
            border: 1px solid {border_strong};
            border-radius: {r_small}px;
            padding: 2px 6px;
            font-size: 10.5px;
            font-weight: 700;
        }}
        .erm-kbd {{
            background-color: {surface_alt};
            color: {fg};
            border: 1px solid {border_strong};
            border-radius: {r_small}px;
            padding: 2px 7px;
            font-size: 11px;
            font-weight: 700;
        }}
        .erm-clickable-lbl:hover {{
            color: {accent_readable};
        }}
        .erm-icon-btn {{
            background: transparent;
            color: {text_control};
            border: 1px solid transparent;
            border-radius: {r_ctrl}px;
            padding: 3px 7px;
            min-width: 28px;
            min-height: 28px;
        }}
        .erm-icon-btn:hover {{
            background-color: {surface_alt};
            color: {fg};
            border-color: {border_strong};
        }}
        .erm-icon-btn:checked,
        .erm-icon-btn.active {{
            color: {accent_readable};
            border-color: {accent};
            background-color: {accent_soft};
        }}
        .erm-row {{
            padding: 8px 10px;
            border: 1px solid transparent;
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
            font-size: 13px;
            font-weight: 600;
            color: {fg};
        }}
        .erm-station-meta {{
            font-size: 11.5px;
            color: {text_secondary};
        }}
        .erm-slot-badge {{
            background-color: {surface_alt};
            color: {accent_readable};
            border: 1px solid {border_strong};
            border-radius: {r_small}px;
            padding: 1px 6px;
            font-size: 10.5px;
            font-weight: 700;
            min-width: 19px;
        }}
        .erm-tag-badge {{
            background-color: {surface_alt};
            color: {text_secondary};
            border: 1px solid {border};
            border-radius: {r_small}px;
            padding: 1px 6px;
            font-size: 10.5px;
        }}
        .erm-now-bar {{
            background-color: {surface};
            border-top: 1px solid {border_strong};
            padding: 8px 14px;
        }}
        .erm-now-bar.narrow {{
            padding: 8px 10px;
        }}
        .erm-now-ctrl-row {{
            margin-top: 6px;
        }}
        .erm-transport-group {{
            background-color: {rgba_css(surface_alt, 0.7)};
            border: 1px solid {border};
            border-radius: 999px;
            padding: 2px 6px;
        }}
        .erm-now-play-btn {{
            min-width: 34px;
            min-height: 34px;
            padding: 0 10px;
            border-radius: 999px;
            background-color: {accent};
            color: {accent_fg};
            border: none;
            font-weight: 700;
        }}
        .erm-now-play-btn:hover {{
            background-color: {blend_hex(accent, "#ffffff" if not is_dark_color(accent) else "#f8fafc", 0.12)};
        }}
        .erm-now-play-btn.playing {{
            background-color: {green};
            color: {on_color(green)};
        }}
        .erm-now-play-btn.retry {{
            background-color: {red};
            color: {on_color(red)};
        }}
        .erm-live-dot {{
            color: {green_readable};
            font-weight: 700;
            font-size: 11.5px;
        }}
        .erm-err-text {{
            color: {red_readable};
            font-size: 11.5px;
            font-weight: 600;
        }}
        .erm-card {{
            background-color: {surface};
            border: 1px solid {border_strong};
            border-radius: {r_card}px;
            padding: 14px 16px;
        }}
        .erm-attribution {{
            background-color: {hud_bg};
            color: {text_secondary};
            border: 1px solid {border};
            border-radius: {r_small}px;
            padding: 3px 8px;
            font-size: 10.5px;
        }}
        .erm-undo-bar {{
            background-color: {surface_alt};
            border: 1px solid {accent};
            border-radius: {r_ctrl}px;
            padding: 6px 10px;
        }}
        .erm-monogram {{
            background-color: {accent_soft};
            color: {accent_readable};
            border: 1px solid {border_strong};
            border-radius: {r_small}px;
            font-size: 11px;
            font-weight: 700;
            min-width: 30px;
            min-height: 30px;
        }}
        .erm-topic-view {{
            background-color: {bg};
        }}
        .erm-topic-card {{
            background-color: {surface};
            border: 1px solid {border};
            border-radius: {r_card}px;
            padding: 11px 14px;
        }}
        .erm-topic-card:hover {{
            border-color: {border_strong};
            background-color: {surface_alt};
        }}
        .erm-topic-card.active {{
            border-color: {accent};
            background-color: {accent_soft};
        }}
        .erm-topic-banner {{
            background-color: {rgba_css(red, 0.14)};
            border: 1px solid {red};
            border-radius: {r_ctrl}px;
            padding: 7px 10px;
        }}
        .erm-seek-row {{
            padding-bottom: 6px;
            margin-bottom: 6px;
            border-bottom: 1px solid {border};
        }}
        .erm-seek-btn {{
            background-color: {surface_alt};
            color: {text_control};
            border: 1px solid {border_strong};
            border-radius: {r_small}px;
            padding: 1px 7px;
            font-size: 10.5px;
            font-weight: 700;
            min-height: 22px;
        }}
        .erm-seek-btn:hover {{
            border-color: {accent};
            color: {accent_readable};
        }}
        .erm-ask-view {{
            background-color: {bg};
        }}
        .erm-ask-card {{
            background-color: {surface};
            border: 1px solid {border};
            border-radius: {r_card}px;
            padding: 12px 14px;
        }}
        .erm-ask-card-accent {{
            background-color: {accent_soft};
            border: 1px solid {accent};
            border-radius: {r_card}px;
            padding: 10px 14px;
        }}
        .erm-ask-answer {{
            background-color: {surface};
            border: 1px solid {border_strong};
            border-radius: {r_card}px;
            padding: 14px 16px;
        }}
        .erm-ask-pill {{
            background-color: {surface_alt};
            color: {accent_readable};
            border: 1px solid {border_strong};
            border-radius: {r_pill}px;
            padding: 3px 10px;
            font-size: 11.5px;
            font-weight: 600;
        }}
        .erm-ask-pill.warn {{
            background-color: {rgba_css(red, 0.14)};
            color: {red_readable};
            border-color: {red};
        }}
        .erm-ask-action-chip {{
            background-color: {accent_soft};
            color: {accent_readable};
            border: 1px solid {accent};
            border-radius: {r_pill}px;
            padding: 4px 12px;
            font-size: 12px;
            font-weight: 600;
            min-height: 28px;
        }}
        .erm-ask-action-chip:hover {{
            background-color: {accent};
            color: {accent_fg};
        }}
        .erm-count-badge {{
            background-color: {accent};
            color: {accent_fg};
            border-radius: 999px;
            padding: 0px 4px;
            margin: 1px;
            font-size: 9px;
            font-weight: 700;
            min-width: 9px;
        }}
        .erm-btn.destructive {{
            color: {red_readable};
            border-color: {rgba_css(red, 0.55)};
        }}
        .erm-btn.destructive:hover {{
            background-color: {rgba_css(red, 0.14)};
            border-color: {red};
            color: {red_readable};
        }}
        separator.erm-menu-sep {{
            background-color: {border};
            min-height: 1px;
            margin: 3px 2px;
        }}
        .erm-sched-time {{
            font-size: 17px;
            font-weight: 700;
            color: {accent_readable};
            min-width: 54px;
        }}
        .erm-sched-row.off .erm-sched-time,
        .erm-sched-row.off .erm-station-name {{
            color: {text_secondary};
        }}
        .erm-tag-badge.warn {{
            color: {red_readable};
            border-color: {red};
        }}
        .erm-error-text {{
            color: {red_readable};
            font-size: 12px;
        }}
        progressbar.erm-ask-progress > trough {{
            min-height: 3px;
            background-color: {surface_alt};
            border-radius: {r_small}px;
        }}
        progressbar.erm-ask-progress > trough > progress {{
            min-height: 3px;
            background-color: {accent};
            border-radius: {r_small}px;
        }}
        .erm-widget-root {{
            background-color: transparent;
        }}
        .erm-widget-root.no-anim,
        .erm-widget-root.no-anim * {{
            transition: none;
        }}
        .erm-widget-strip {{
            background-color: {surface_alt};
            border: 1px solid {border};
            border-radius: {r_card}px;
            padding: 6px 10px;
            transition: background-color 220ms ease, border-color 220ms ease;
        }}
        .erm-widget-strip.active {{
            background-color: {blend_hex(surface_alt, accent, 0.08)};
            border-color: {rgba_css(accent, 0.45)};
        }}
        .erm-widget-strip.error {{
            border-color: {rgba_css(red, 0.65)};
        }}
        .erm-widget-preset {{
            background-color: {surface_alt};
            color: {text_secondary};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
            padding: 2px 8px;
            min-height: 26px;
            font-size: 12px;
            font-weight: 600;
            transition: background-color 140ms ease, border-color 140ms ease;
        }}
        .erm-widget-preset:hover {{
            background-color: {surface_raised};
            color: {fg};
        }}
        .erm-widget-preset.active {{
            background-color: {rgba_css(accent, 0.18)};
            border-color: {accent};
            color: {accent_readable};
        }}
        .erm-widget-hero {{
            background-color: {surface_alt};
            border: 1px solid {border};
            border-radius: {r_card}px;
            padding: 10px 12px;
            transition: background-color 220ms ease, border-color 220ms ease;
        }}
        .erm-widget-hero.active {{
            background-color: {blend_hex(surface_alt, accent, 0.08)};
            border-color: {rgba_css(accent, 0.45)};
        }}
        .erm-widget-hero.error {{
            border-color: {rgba_css(red, 0.65)};
        }}
        .erm-widget-play-btn {{
            min-width: 44px;
            min-height: 44px;
            padding: 0;
            border-radius: 999px;
            background-color: {accent};
            color: {accent_fg};
            border: none;
            font-size: 16px;
            font-weight: 700;
            transition: transform 120ms ease, background-color 180ms ease;
        }}
        .erm-widget-play-btn:hover {{
            background-color: {blend_hex(accent, "#ffffff" if not is_dark_color(accent) else "#f8fafc", 0.12)};
        }}
        .erm-widget-play-btn:active {{
            transform: scale(0.93);
        }}
        .erm-widget-play-btn:disabled {{
            opacity: 0.45;
        }}
        .erm-widget-badge {{
            font-size: 11px;
            font-weight: 700;
            padding: 1px 6px;
            border-radius: {r_small}px;
            background-color: {surface_raised};
            color: {text_secondary};
        }}
        .erm-widget-badge.active {{
            background-color: {rgba_css(accent, 0.22)};
            color: {accent_readable};
        }}
        .erm-widget-sched-box {{
            background-color: {surface_alt};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
        }}
        .erm-widget-sched-box.warn {{
            border-color: {rgba_css(red, 0.6)};
        }}
        .erm-widget-sched-strip {{
            background: transparent;
            border: none;
            padding: 6px 10px;
            min-height: 36px;
            border-radius: {r_ctrl}px;
            color: {fg};
        }}
        .erm-widget-sched-strip:hover {{
            background-color: {surface_raised};
        }}
        .erm-widget-sched-drawer {{
            padding: 4px 10px 8px 10px;
            border-top: 1px solid {border};
        }}
        .erm-widget-sched-badge {{
            font-size: 11px;
            font-weight: 600;
            padding: 1px 5px;
            border-radius: {r_small}px;
            background-color: {rgba_css(accent, 0.18)};
            color: {accent_readable};
        }}
        .erm-widget-sched-badge.paused {{
            background-color: {surface_raised};
            color: {text_secondary};
        }}
        .erm-widget-slot {{
            font-size: 11px;
            font-weight: 600;
            padding: 1px 5px;
            border-radius: {r_small}px;
            background-color: {surface_raised};
            color: {text_secondary};
        }}
        .erm-widget-chip {{
            background-color: {surface_alt};
            color: {text_secondary};
            border: 1px solid {border};
            border-radius: {r_ctrl}px;
            padding: 4px 10px;
            min-height: 32px;
            font-size: 12px;
            font-weight: 600;
            transition: background-color 150ms ease, border-color 150ms ease;
        }}
        .erm-widget-chip:hover {{
            background-color: {surface_raised};
            color: {fg};
        }}
        .erm-widget-chip.active {{
            background-color: {rgba_css(accent, 0.18)};
            border-color: {accent};
            color: {accent_readable};
        }}
        .erm-widget-row {{
            border-radius: {r_ctrl}px;
            padding: 4px 6px;
            transition: background-color 140ms ease;
        }}
        .erm-widget-row:hover {{
            background-color: {surface_raised};
        }}
        .erm-widget-row.active {{
            background-color: {rgba_css(accent, 0.14)};
        }}
        .erm-widget-art {{
            min-width: 44px;
            min-height: 44px;
            border-radius: {r_ctrl}px;
            background-color: {surface_raised};
            color: {text_secondary};
            font-size: 20px;
        }}
        .erm-widget-art.active {{
            background-color: {rgba_css(accent, 0.22)};
            color: {accent_readable};
        }}
        .erm-widget-episodes {{
            margin-left: 16px;
            padding-left: 8px;
            border-left: 2px solid {border};
        }}
        .erm-widget-error-banner {{
            background-color: {rgba_css(red, 0.16)};
            border: 1px solid {rgba_css(red, 0.5)};
            border-radius: {r_ctrl}px;
            padding: 6px 8px;
            color: {red_readable};
        }}
        progressbar.erm-widget-progress > trough {{
            min-height: 3px;
            background-color: {surface_raised};
            border-radius: 2px;
        }}
        progressbar.erm-widget-progress > trough > progress {{
            min-height: 3px;
            background-color: {accent};
            border-radius: 2px;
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
