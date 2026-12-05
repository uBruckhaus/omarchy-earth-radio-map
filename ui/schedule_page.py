"""Schedule page ("SCHEDULE"): every scheduled start, grouped Today / Tomorrow / Later / Off & past."""

from __future__ import annotations

import datetime as _dt
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from radio.i18n import N_, _
from radio.schedule_text import (
    day_group,
    duration_label,
    format_date,
    format_relative,
    format_time,
    format_when,
    repeat_label,
    status_label,
)
from radio.schedules import TIMER_FAILED_TEXT, ScheduleEntry

UNDO_AUTO_DISMISS_MS = 7000
GROUPS = (
    ("today", N_("Today")),
    ("tomorrow", N_("Tomorrow")),
    ("later", N_("Later")),
    ("off", N_("Off & past")),
)


def group_entries(entries: list[ScheduleEntry], now: int, paused: bool,
                  tz: _dt.tzinfo | None = None) -> dict[str, list[ScheduleEntry]]:
    """Entries with a next start by its day (earliest first, also while paused); switched-off and
    finished ones under "off" (newest first)."""
    out: dict[str, list[ScheduleEntry]] = {key: [] for key, _label in GROUPS}
    for e in entries:
        if e.enabled and e.next_fire_epoch > 0:
            out[day_group(max(e.next_fire_epoch, now), now, tz)].append(e)
        else:
            out["off"].append(e)
    for key in ("today", "tomorrow", "later"):
        out[key].sort(key=lambda e: (e.next_fire_epoch, e.created_at))
    out["off"].sort(key=lambda e: (-(e.recurrence.start_at or e.created_at), e.id))
    return out


class SchedulePage(Gtk.ScrolledWindow):
    def __init__(
        self,
        *,
        on_back: Callable[[], None],
        on_add: Callable[[], None],
        on_edit: Callable[[ScheduleEntry], None],
        on_delete: Callable[[ScheduleEntry], None],
        on_toggle: Callable[[ScheduleEntry, bool], None],
        on_pause: Callable[[bool], None],
        on_undo: Callable[[], None],
    ) -> None:
        super().__init__()
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._on_edit = on_edit
        self._on_delete = on_delete
        self._on_toggle = on_toggle
        self._on_pause = on_pause
        self._syncing = False
        self._undo_timer_id = 0

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.set_margin_top(16)
        outer.set_margin_bottom(24)
        outer.set_margin_start(20)
        outer.set_margin_end(20)

        # Header row: [← Back · ⌫]  SCHEDULE
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        back_btn = Gtk.Button(label=f"← {_('Back')} · ⌫")
        back_btn.add_css_class("erm-btn")
        back_btn.set_tooltip_text(_("Back to map (Backspace, Esc)"))
        back_btn.connect("clicked", lambda _b: on_back())
        hdr.append(back_btn)
        title = Gtk.Label(label=_("SCHEDULE"))
        title.add_css_class("erm-section-title")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        hdr.append(title)
        outer.append(hdr)

        # Actions row: [Add start…]  ……  Pause all [switch]
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        add_btn = Gtk.Button(label=f"+ {_('Add start…')}")
        add_btn.add_css_class("erm-btn")
        add_btn.add_css_class("accent")
        add_btn.set_focus_on_click(False)
        add_btn.connect("clicked", lambda _b: on_add())
        actions.append(add_btn)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        actions.append(spacer)
        pause_lbl = Gtk.Label(label=_("Pause all"))
        pause_lbl.add_css_class("erm-station-name")
        actions.append(pause_lbl)
        self._pause_sw = Gtk.Switch()
        self._pause_sw.set_valign(Gtk.Align.CENTER)
        self._pause_sw.set_tooltip_text(_("Nothing starts while paused; your list stays."))
        self._pause_sw.connect("notify::active", self._on_pause_switch)
        actions.append(self._pause_sw)
        outer.append(actions)

        # Undo bar (after Delete)
        self._undo_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._undo_bar.add_css_class("erm-undo-bar")
        self._undo_lbl = Gtk.Label(label="")
        self._undo_lbl.add_css_class("erm-station-meta")
        self._undo_lbl.set_hexpand(True)
        self._undo_lbl.set_xalign(0.0)
        self._undo_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._undo_bar.append(self._undo_lbl)
        undo_btn = Gtk.Button(label=_("Undo"))
        undo_btn.add_css_class("erm-btn")
        undo_btn.set_focus_on_click(False)
        undo_btn.connect("clicked", lambda _b: (self.show_undo(None), on_undo()))
        self._undo_bar.append(undo_btn)
        self._undo_bar.set_visible(False)
        outer.append(self._undo_bar)

        self._paused_lbl = Gtk.Label(label=_("Paused: no station starts until you switch Pause all off."))
        self._paused_lbl.add_css_class("erm-err-text")
        self._paused_lbl.set_xalign(0.0)
        self._paused_lbl.set_wrap(True)
        self._paused_lbl.set_visible(False)
        outer.append(self._paused_lbl)

        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.append(self._list_box)

        self._hint_lbl = Gtk.Label(label="")
        self._hint_lbl.add_css_class("erm-station-meta")
        self._hint_lbl.set_xalign(0.0)
        self._hint_lbl.set_wrap(True)
        self._hint_lbl.set_margin_top(4)
        outer.append(self._hint_lbl)
        self._timer_err_lbl = Gtk.Label(label=_(TIMER_FAILED_TEXT))
        self._timer_err_lbl.add_css_class("erm-err-text")
        self._timer_err_lbl.set_xalign(0.0)
        self._timer_err_lbl.set_wrap(True)
        self._timer_err_lbl.set_visible(False)
        outer.append(self._timer_err_lbl)
        self.set_timer_available(True)

        self.set_child(outer)

    # -- public

    def set_timer_available(self, available: bool) -> None:
        self._hint_lbl.set_text(
            _("Starts also work while the app is closed. A sleeping PC is not woken.")
            if available
            else _("Starts work while Earth Radio Map is running (closed-app starts need the installed plugin). A sleeping PC is not woken.")
        )

    def set_timer_failed(self, failed: bool) -> None:
        """The systemd timer could not be armed (TimerSync.sync() "failed"/"conflict"): say that
        closed-app starts will not happen, until a later sync arms it."""
        self._timer_err_lbl.set_visible(bool(failed))

    def set_entries(self, entries: list[ScheduleEntry], *, paused: bool, now: int,
                    tz: _dt.tzinfo | None = None) -> None:
        self._syncing = True
        try:
            self._pause_sw.set_active(paused)
        finally:
            self._syncing = False
        self._paused_lbl.set_visible(paused and bool(entries))

        child = self._list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list_box.remove(child)
            child = nxt

        if not entries:
            empty = Gtk.Label(
                label=_("No scheduled starts yet. Use “Schedule start…” in any station's ⋯ menu, or Add start….")
            )
            empty.add_css_class("erm-station-meta")
            empty.set_wrap(True)
            empty.set_xalign(0.5)
            empty.set_justify(Gtk.Justification.CENTER)
            empty.set_margin_top(28)
            self._list_box.append(empty)
            return

        groups = group_entries(entries, now, paused, tz)
        for key, label in GROUPS:
            items = groups[key]
            if not items:
                continue
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            card.add_css_class("erm-card")
            head = Gtk.Label(label=_(label).upper())
            head.add_css_class("erm-section-title")
            head.set_xalign(0.0)
            card.append(head)
            for entry in items:
                card.append(self._build_row(entry, now, paused, tz, off=key == "off"))
            self._list_box.append(card)

    def show_undo(self, text: str | None) -> None:
        if self._undo_timer_id:
            GLib.source_remove(self._undo_timer_id)
            self._undo_timer_id = 0
        if text:
            self._undo_lbl.set_text(text)
            self._undo_bar.set_visible(True)
            self._undo_timer_id = GLib.timeout_add(UNDO_AUTO_DISMISS_MS, self._on_undo_timeout)
        else:
            self._undo_bar.set_visible(False)

    # -- internals

    def _on_undo_timeout(self) -> bool:
        self._undo_timer_id = 0
        self._undo_bar.set_visible(False)
        return False

    def _on_pause_switch(self, sw: Gtk.Switch, _pspec) -> None:
        if not self._syncing:
            self._on_pause(bool(sw.get_active()))

    def _build_row(self, entry: ScheduleEntry, now: int, paused: bool, tz, *, off: bool) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.add_css_class("erm-row")
        row.add_css_class("erm-sched-row")
        if off:
            row.add_css_class("off")

        rec = entry.recurrence
        shown_epoch = entry.next_fire_epoch or (rec.start_at if rec.kind == "once" else 0)
        time_lbl = Gtk.Label(label=format_time(shown_epoch, tz) if shown_epoch else rec.local_time or "--:--")
        time_lbl.add_css_class("erm-sched-time")
        time_lbl.set_valign(Gtk.Align.CENTER)
        row.append(time_lbl)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        name_lbl = Gtk.Label(label="")
        name_lbl.set_text(entry.station.display_name)
        name_lbl.add_css_class("erm-station-name")
        name_lbl.set_xalign(0.0)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_width_chars(8)
        info.append(name_lbl)

        if entry.display_label:
            lab = Gtk.Label(label="")
            lab.set_text(entry.display_label)
            lab.add_css_class("erm-station-meta")
            lab.set_xalign(0.0)
            lab.set_ellipsize(Pango.EllipsizeMode.END)
            lab.set_width_chars(8)
            info.append(lab)

        if entry.enabled and entry.next_fire_epoch > 0:
            meta = f"{format_date(entry.next_fire_epoch, tz)} · {format_relative(entry.next_fire_epoch - now)}"
            if paused:
                meta = f"{format_date(entry.next_fire_epoch, tz)} · {_('Paused')}"
        elif rec.kind == "once" and rec.start_at:
            meta = format_when(rec.start_at, tz)
            if entry.last_status:
                meta = f"{meta} · {status_label(entry.last_status)}"
        else:
            meta = _("Off")
            if entry.last_status:
                meta = f"{meta} · {_('Last: {0}').format(status_label(entry.last_status))}"
        meta_lbl = Gtk.Label(label=meta)
        meta_lbl.add_css_class("erm-station-meta")
        meta_lbl.set_xalign(0.0)
        meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        meta_lbl.set_width_chars(8)
        info.append(meta_lbl)

        badges = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        badges.append(self._badge(repeat_label(rec)))
        if entry.duration_min > 0:
            badges.append(self._badge(duration_label(entry.duration_min)))
        if entry.source == "programme":
            badges.append(self._badge(_("Programme"), tooltip=_("Started from the programme guide")))
        elif entry.source == "ai":
            badges.append(self._badge(_("AI"), tooltip=_("Created by Ask AI")))
        if entry.last_status in ("missed", "error") and entry.enabled:
            badges.append(self._badge(_("Last: {0}").format(status_label(entry.last_status)), warn=True))
        info.append(badges)
        row.append(info)

        sw = Gtk.Switch()
        sw.set_valign(Gtk.Align.CENTER)
        sw.set_active(entry.enabled)
        past_once = rec.kind == "once" and rec.start_at <= now
        if past_once and not entry.enabled:
            sw.set_sensitive(False)
            sw.set_tooltip_text(_("This time has passed. Edit it to pick a new time."))
        else:
            sw.set_tooltip_text(_("On / off"))
        sw.connect("notify::active", lambda s, _p, e=entry: self._on_toggle(e, bool(s.get_active())))
        row.append(sw)

        edit_btn = Gtk.Button(label=_("Edit"))
        edit_btn.add_css_class("erm-btn")
        edit_btn.set_focus_on_click(False)
        edit_btn.set_valign(Gtk.Align.CENTER)
        edit_btn.connect("clicked", lambda _b, e=entry: self._on_edit(e))
        row.append(edit_btn)

        del_btn = Gtk.Button(label="✕")
        del_btn.add_css_class("erm-icon-btn")
        del_btn.set_focus_on_click(False)
        del_btn.set_valign(Gtk.Align.CENTER)
        del_btn.set_tooltip_text(_("Delete"))
        del_btn.connect("clicked", lambda _b, e=entry: self._on_delete(e))
        row.append(del_btn)
        return row

    @staticmethod
    def _badge(text: str, *, tooltip: str = "", warn: bool = False) -> Gtk.Label:
        lbl = Gtk.Label(label="")
        lbl.set_text(text)
        lbl.add_css_class("erm-tag-badge")
        if warn:
            lbl.add_css_class("warn")
        if tooltip:
            lbl.set_tooltip_text(tooltip)
        return lbl
