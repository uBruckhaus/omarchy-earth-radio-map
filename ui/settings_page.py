"""Settings page matching Omarchy & Maprisma conventions."""

from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from radio.i18n import SUPPORTED_LANGUAGES, _, language_name, system_language
from radio.map_skins import MAP_SKINS


class SettingsPage(Gtk.ScrolledWindow):
    def __init__(
        self,
        *,
        settings: dict[str, Any],
        on_back: Callable[[], None],
        on_change: Callable[[str, Any], None],
        on_refresh_catalog: Callable[[], None],
        on_sync_maprisma: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._on_back = on_back
        self._on_change = on_change
        self._on_refresh_catalog = on_refresh_catalog
        self._ready = False

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        outer.set_margin_top(16)
        outer.set_margin_bottom(24)
        outer.set_margin_start(20)
        outer.set_margin_end(20)
        outer.set_halign(Gtk.Align.FILL)
        outer.set_hexpand(True)

        # Header row: [← Back · ⌫]  SETTINGS
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        back_btn = Gtk.Button(label=f"← {_('Back')} · ⌫")
        back_btn.add_css_class("erm-btn")
        back_btn.set_tooltip_text(_("Back to map (Backspace, Esc)"))
        back_btn.connect("clicked", lambda _b: self._on_back())
        hdr.append(back_btn)

        title = Gtk.Label(label=_("SETTINGS"))
        title.add_css_class("erm-section-title")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        hdr.append(title)
        outer.append(hdr)

        # Card 1: Window & Language
        card_win = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_win.add_css_class("erm-card")
        card_win.append(self._heading(_("Window & Interface")))

        # Language (first row per Omarchy conventions)
        lang_ids = ["auto"] + [c for c, _n in SUPPORTED_LANGUAGES]
        lang_labels = [_("System ({0})").format(language_name(system_language()))] + [
            n for _c, n in SUPPORTED_LANGUAGES
        ]
        self._lang_dd = self._dropdown(lang_ids, lang_labels, settings.get("language", "auto"), "language")
        card_win.append(self._row(_("Language"), self._lang_dd, _("Interface language (restarts window)")))

        # Appearance
        app_ids = ["system", "dark", "light"]
        app_labels = [_("Follow the desktop"), _("Dark"), _("Light")]
        self._app_dd = self._dropdown(app_ids, app_labels, settings.get("appearance", "system"), "appearance")
        card_win.append(self._row(_("Appearance"), self._app_dd, _("Color scheme")))

        # Corners
        cor_ids = ["windows", "rounded", "slight", "square"]
        cor_labels = [_("Follow the desktop"), _("Rounded"), _("Slightly rounded"), _("Square")]
        self._cor_dd = self._dropdown(cor_ids, cor_labels, settings.get("corners", "windows"), "corners")
        card_win.append(self._row(_("Corners"), self._cor_dd, _("Button and panel corner rounding")))

        # F12 screenshots
        self._shot_sw = self._switch(bool(settings.get("screenshots", True)), "screenshots")
        card_win.append(
            self._row(
                _("F12 screenshots"),
                self._shot_sw,
                _("Save screenshots of the window to ~/Pictures/Earth Radio Map"),
            )
        )
        outer.append(card_win)

        # Card 2: Map & 3D Atlas
        card_map = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_map.add_css_class("erm-card")
        card_map.append(self._heading(_("Map & 3D Atlas")))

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
        outer.append(card_map)

        # Card 3: Radio Directory & Sync
        card_dir = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card_dir.add_css_class("erm-card")
        card_dir.append(self._heading(_("Radio Directory")))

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
        outer.append(card_dir)

        self.set_child(outer)
        self._ready = True

    def set_catalog_info(self, count: int, source_label: str, loading: bool) -> None:
        self._catalog_lbl.set_text(_("{0} stations · {1}").format(count, source_label))
        self._refresh_btn.set_sensitive(not loading)

    def sync_toggles(
        self,
        *,
        skin_id: str,
        show_borders: bool,
        auto_rotate: bool,
        day_night: bool = True,
    ) -> None:
        self._ready = False
        if skin_id in self._skin_ids:
            self._skin_dd.set_selected(self._skin_ids.index(skin_id))
        self._borders_sw.set_active(show_borders)
        self._rot_sw.set_active(auto_rotate)
        self._day_night_sw.set_active(day_night)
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

    def _emit(self, key: str, value: Any) -> None:
        if self._ready:
            self._on_change(key, value)
