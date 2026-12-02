"""Settings › "Programme guides & stations" (SPEC §10.3): one row per continent with its station and
guide counts, update state, an on/off switch for its guides and Update (spinner, progress, Cancel),
plus "Check for updates" and "Update all". Network only on these clicks (the app does the work)."""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.continents import VIEW_BY_ID
from radio.guides import CONTINENTS
from radio.i18n import N_, _
from radio.schedule_text import format_date

ERROR_TEXTS = {
    "offline": N_("Could not reach the list (offline?)."),
    "http": N_("The list is not available right now."),
    "signature": N_("The list's signature is not valid: nothing was changed."),
    "no_ssh_keygen": N_("Updates need ssh-keygen (OpenSSH) to check the signature."),
    "format": N_("The list has an unknown format: nothing was changed."),
    "rollback": N_("The list is older than the installed one: nothing was changed."),
    "hash": N_("A file does not match the signed list: the previous one is kept."),
    "invalid": N_("The list for this continent is not valid: the previous one is kept."),
    "missing": N_("There is no list for this continent yet."),
    "storage": N_("The list could not be saved."),
    "stations": N_("The stations could not be loaded (offline?)."),
}


@dataclass
class ContinentRow:
    id: str
    stations: int = 0
    guides: int = 0
    updated_at: int = 0
    enabled: bool = True
    available: bool | None = None          # None: not checked yet
    busy: bool = False
    progress: str = ""
    error: str = ""                        # an ERROR_TEXTS key


def continent_name(cid: str) -> str:
    view = VIEW_BY_ID.get(cid)
    return _(view.label_key) if view is not None else cid


def counts_text(row: ContinentRow) -> str:
    if not row.enabled:
        return _("{0} stations in your list · programme guides off").format(row.stations)
    return _("{0} stations in your list · programme guides for {1} stations").format(row.stations, row.guides)


def status_text(row: ContinentRow, tz: _dt.tzinfo | None = None) -> str:
    if row.busy:
        return row.progress or _("Updating…")
    if row.available:
        return _("Update available")
    if row.updated_at:
        return _("Updated {0}").format(format_date(row.updated_at, tz))
    return _("Never updated")


def error_text(code: str) -> str:
    return _(ERROR_TEXTS[code]) if code in ERROR_TEXTS else (_("Update failed.") if code else "")


class GuidesSection(Gtk.Box):
    def __init__(self, *, on_check: Callable[[], None], on_update_all: Callable[[], None],
                 on_update: Callable[[str], None], on_cancel: Callable[[], None],
                 on_toggle: Callable[[str, bool], None], tz: _dt.tzinfo | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("erm-card")
        self._on_update = on_update
        self._on_cancel = on_cancel
        self._on_toggle = on_toggle
        self._tz = tz
        self._rows: dict[str, dict] = {}
        self._syncing = False
        self._busy = False

        title = Gtk.Label(label=_("Programme guides & stations").upper())
        title.add_css_class("erm-section-title")
        title.set_xalign(0.0)
        self.append(title)

        hint = Gtk.Label(label=_("Lists are signed by the developer; only programme guide addresses and station "
                                 "data are downloaded — never code."))
        hint.add_css_class("erm-station-meta")
        hint.set_wrap(True)
        hint.set_xalign(0.0)
        self.append(hint)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._head_lbl = Gtk.Label(label="")
        self._head_lbl.add_css_class("erm-station-meta")
        self._head_lbl.set_xalign(0.0)
        self._head_lbl.set_hexpand(True)
        self._head_lbl.set_wrap(True)
        head.append(self._head_lbl)
        self._check_btn = Gtk.Button(label=_("Check for updates"))
        self._check_btn.add_css_class("erm-btn")
        self._check_btn.connect("clicked", lambda _b: on_check())
        head.append(self._check_btn)
        self._all_btn = Gtk.Button(label=_("Update all"))
        self._all_btn.add_css_class("erm-btn")
        self._all_btn.connect("clicked", lambda _b: on_update_all())
        head.append(self._all_btn)
        self.append(head)

        for cid in CONTINENTS:
            self.append(self._build_row(cid))

    def _build_row(self, cid: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(True)
        name = Gtk.Label(label=continent_name(cid))
        name.add_css_class("erm-station-name")
        name.set_xalign(0.0)
        col.append(name)
        meta = Gtk.Label(label="")
        meta.add_css_class("erm-station-meta")
        meta.set_xalign(0.0)
        meta.set_wrap(True)                  # the longer counts must never hide the update status
        meta.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        col.append(meta)
        line.append(col)
        spinner = Gtk.Spinner()
        spinner.set_visible(False)
        spinner.set_valign(Gtk.Align.CENTER)
        line.append(spinner)
        switch = Gtk.Switch()
        switch.set_valign(Gtk.Align.CENTER)
        switch.set_tooltip_text(_("Programme guides for this continent"))
        switch.connect("notify::active", lambda s, _p, c=cid: None if self._syncing else self._on_toggle(c, s.get_active()))
        line.append(switch)
        btn = Gtk.Button(label=_("Update"))
        btn.add_css_class("erm-btn")
        btn.set_valign(Gtk.Align.CENTER)
        btn.connect("clicked", lambda _b, c=cid: self._on_row_button(c))
        line.append(btn)
        box.append(line)
        err = Gtk.Label(label="")
        err.add_css_class("erm-error-text")
        err.set_xalign(0.0)
        err.set_wrap(True)
        err.set_visible(False)
        box.append(err)
        self._rows[cid] = {"meta": meta, "spinner": spinner, "switch": switch, "button": btn, "error": err,
                           "busy": False}
        return box

    def _on_row_button(self, cid: str) -> None:
        if self._rows[cid]["busy"]:
            self._on_cancel()
        else:
            self._on_update(cid)

    def set_row(self, row: ContinentRow) -> None:
        w = self._rows.get(row.id)
        if w is None:
            return
        w["busy"] = row.busy
        w["meta"].set_text(f"{counts_text(row)} · {status_text(row, self._tz)}")
        w["spinner"].set_visible(row.busy)
        if row.busy:
            w["spinner"].start()
        else:
            w["spinner"].stop()
        self._syncing = True
        try:
            w["switch"].set_active(row.enabled)
        finally:
            self._syncing = False
        w["button"].set_label(_("Cancel") if row.busy else _("Update"))
        w["button"].set_sensitive(row.busy or not self._busy)
        text = error_text(row.error)
        w["error"].set_text(text)
        w["error"].set_visible(bool(text))

    def set_busy(self, busy: bool, text: str = "") -> None:
        """While a check or an update runs, only its Cancel stays active."""
        self._busy = busy
        self._check_btn.set_sensitive(not busy)
        self._all_btn.set_sensitive(not busy)
        for w in self._rows.values():
            w["button"].set_sensitive(w["busy"] or not busy)
        self._head_lbl.set_text(text)
