"""Answer card of the Ask AI category "Programme & schedule" (SPEC §7).

Search results are grouped by day (time, station, title, description snippet) with "Schedule"
(creates the start at once; the row then offers Undo), "Programme…" and "Play now" (while on air).
A start, change or deletion the Ask understood is only a proposal: the card shows the action and every
affected start (time, days, stop time, station, repeat) with Confirm / Cancel, and only Confirm saves it
(``actions.confirm`` → ``programme_ai.confirm_answer``); Cancel saves nothing. After Confirm the card shows
what was done with Undo / Edit / "Open schedule"; fields the code had to guess carry an "assumed" mark.
All remote text is set with ``set_text`` (never markup).
"""

from __future__ import annotations

import datetime as _dt
import time
from dataclasses import dataclass
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from radio.i18n import N_, _
from radio.programme_ai import HitSchedule, ProgrammeAnswer, ProgrammeHit
from radio.schedule_text import format_date, format_time, format_when, repeat_label
from radio.schedules import ScheduleEntry

from .programme_dialog import collapse_description, day_label, source_line

MAX_ROWS_SHOWN = 60
ASSUMED_LABELS = {"day_from": N_("day"), "time_from": N_("time"), "time_to": N_("stop time")}
ERRORS = {
    "past": N_("That time has already passed."),
    "time": N_("No start time was found in the request."),
    "duration": N_("The stop time must be between 1 minute and 12 hours after the start."),
    "days": N_("Which days should it repeat on?"),
    "full": N_("There are too many scheduled starts."),
    "station": N_("This station cannot be scheduled."),
}


@dataclass
class ProgrammeCardActions:
    schedule_hit: Callable[[ProgrammeHit], HitSchedule | None]
    undo_hit: Callable[[HitSchedule], bool]
    open_programme: Callable[[ProgrammeHit], None]
    play_hit: Callable[[ProgrammeHit], None]
    can_play: Callable[[ProgrammeHit], bool]
    undo_answer: Callable[[ProgrammeAnswer], bool | None]
    edit_entry: Callable[[ScheduleEntry], None]
    open_schedule: Callable[[], None]
    pick_station: Callable[[ProgrammeAnswer, str], None]
    pick_entry: Callable[[ProgrammeAnswer, str], None]
    schedule_manual: Callable[[ProgrammeAnswer], None]
    # Confirm on a proposal: saves it and returns the result answer (None: not saved, error shown)
    confirm: Callable[[ProgrammeAnswer], ProgrammeAnswer | None]


def _label(text: str, *classes: str, wrap: bool = True, lines: int = 0) -> Gtk.Label:
    lbl = Gtk.Label(label="")
    lbl.set_use_markup(False)
    lbl.set_text(collapse_description(text) if lines else text)
    lbl.set_xalign(0.0)
    for c in classes:
        lbl.add_css_class(c)
    if wrap:
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if lines:
        lbl.set_lines(lines)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
    return lbl


def _button(text: str, cb: Callable[[], None], *, accent: bool = False) -> Gtk.Button:
    btn = Gtk.Button(label=text)
    btn.add_css_class("erm-btn")
    if accent:
        btn.add_css_class("accent")
    btn.set_focus_on_click(False)
    btn.connect("clicked", lambda _b: cb())
    return btn


def entry_line(entry: ScheduleEntry, tz: _dt.tzinfo) -> str:
    """"Thu 3 Dec, 07:00–08:00 · Deutschlandfunk · Once"."""
    fire = entry.next_fire_epoch or entry.recurrence.start_at
    when = format_when(fire, tz) if fire else entry.recurrence.local_time
    if entry.duration_min and fire:
        when += "–" + format_time(fire + entry.duration_min * 60, tz)
    return f"{when} · {entry.station.display_name} · {repeat_label(entry.recurrence)}"


def build_card(ans: ProgrammeAnswer, tz: _dt.tzinfo, actions: ProgrammeCardActions,
               now: Callable[[], float] = time.time) -> Gtk.Widget:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    _fill(box, ans, tz, actions, now)
    return box


def _clear(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        box.remove(child)
        child = box.get_first_child()


def _fill(box: Gtk.Box, ans: ProgrammeAnswer, tz: _dt.tzinfo, actions: ProgrammeCardActions,
          now: Callable[[], float]) -> None:
    interp = ans.interp
    if interp.used_rules:
        note = _("Understood without AI.")
        if interp.ai_note and interp.ai_note != "invalid":
            note = _("The AI helper did not answer ({0}). Understood without AI.").format(interp.ai_note[:80])
        elif interp.ai_note == "invalid":
            note = _("The AI answer could not be used. Understood without AI.")
        box.append(_label(note, "erm-station-meta"))
    kind = ans.kind
    if kind == "search":
        _search(box, ans, tz, actions, now)
    elif kind == "confirm":
        _proposal(box, ans, tz, actions, now)
    elif kind == "stale":
        box.append(_label(_("This scheduled start was changed in the meantime. Nothing was saved; please ask again."),
                          "erm-station-name"))
        box.append(_button(_("Open schedule"), actions.open_schedule))
    elif kind in ("scheduled", "modified"):
        title = _("Scheduled: {0}") if kind == "scheduled" else _("Changed: {0}")
        box.append(_label(title.format(entry_line(ans.entry, tz)), "erm-station-name"))
        _assumed(box, ans)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        undo = _button(_("Undo"), lambda: None)
        edit = _button(_("Edit"), lambda: actions.edit_entry(ans.entry))
        stale_note = lambda: box.append(
            _label(_("Cannot undo: this scheduled start was changed in the meantime."), "erm-station-meta")
        )
        # an undone new start is gone: nothing left to edit
        undo.connect(
            "clicked",
            lambda b: _undo_clicked(
                b, ans, actions, disable=[edit] if kind == "scheduled" else [], on_stale=stale_note,
            ),
        )
        row.append(undo)
        row.append(edit)
        row.append(_button(_("Open schedule"), actions.open_schedule))
        box.append(row)
    elif kind == "list":
        if ans.entries:
            for e in ans.entries[:30]:
                box.append(_label(entry_line(e, tz), "erm-row"))
        else:
            box.append(_label(_("No scheduled starts."), "erm-station-meta"))
        box.append(_button(_("Open schedule"), actions.open_schedule))
    elif kind == "deleted":
        box.append(_label(_("Deleted:"), "erm-station-name"))
        for e in ans.entries[:30]:
            box.append(_label(entry_line(e, tz), "erm-station-meta"))
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        undo = _button(_("Undo"), lambda: None)
        stale_note = lambda: box.append(
            _label(_("Cannot undo: this scheduled start was changed in the meantime."), "erm-station-meta")
        )
        undo.connect("clicked", lambda b: _undo_clicked(b, ans, actions, on_stale=stale_note))
        row.append(undo)
        row.append(_button(_("Open schedule"), actions.open_schedule))
        box.append(row)
    elif kind == "pick_station":
        box.append(_label(_("Several stations match. Which one do you mean?"), "erm-station-name"))
        box.append(_chips([(name, lambda k=key: actions.pick_station(ans, k)) for key, name in ans.candidates]))
    elif kind == "pick_entry":
        box.append(_label(_("Several scheduled starts match. Which one?"), "erm-station-name"))
        box.append(_chips([(entry_line(e, tz), lambda i=e.id: actions.pick_entry(ans, i)) for e in ans.entries]))
    elif kind in ("no_station", "no_guide", "need_editor"):
        if kind == "no_station":
            msg = (_("No station found for “{0}”.").format(ans.message) if ans.message
                   else _("No station found."))
        elif kind == "no_guide":
            msg = (_("No programme guide for {0}.").format(ans.message) if ans.message
                   else _("None of these stations has a programme guide."))
        else:
            msg = _(ERRORS.get(ans.message, ERRORS["time"]))
        box.append(_label(msg, "erm-station-name"))
        if kind != "no_guide" or ans.resolved.intent == "schedule_start":
            box.append(_button(_("Schedule a start…"), lambda: actions.schedule_manual(ans), accent=True))
    elif kind == "nothing":
        box.append(_label(_("No matching scheduled start found."), "erm-station-name"))
        box.append(_button(_("Open schedule"), actions.open_schedule))
    else:
        box.append(_label(_("This does not look like a question about programmes or scheduled starts."),
                          "erm-station-name"))


PROPOSAL_TITLES = {
    "create": N_("Create this scheduled start?"),
    "modify": N_("Change this scheduled start?"),
    "delete": N_("Delete these scheduled starts?"),
}


def proposal_lines(ans: ProgrammeAnswer, tz: _dt.tzinfo) -> list[str]:
    """Every start a proposal touches: time (–stop), station and repeat/days."""
    if ans.action == "create" and ans.entry is not None:
        return [entry_line(ans.entry, tz)]
    if ans.action == "modify" and ans.before is not None and ans.after is not None:
        return [_("Now: {0}").format(entry_line(ans.before, tz)), _("New: {0}").format(entry_line(ans.after, tz))]
    if ans.action == "delete":
        return [entry_line(e, tz) for e in ans.entries]
    return []


def _proposal(box: Gtk.Box, ans: ProgrammeAnswer, tz: _dt.tzinfo, actions: ProgrammeCardActions,
              now: Callable[[], float]) -> None:
    """A start, change or deletion the Ask understood: shown, saved only by Confirm."""
    box.append(_label(_(PROPOSAL_TITLES.get(ans.action, PROPOSAL_TITLES["create"])), "erm-station-name"))
    for line in proposal_lines(ans, tz):
        box.append(_label(line, "erm-row"))
    _assumed(box, ans)
    box.append(_label(_("Nothing is saved until you click Confirm."), "erm-station-meta"))
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    confirm = _button(_("Confirm"), lambda: None, accent=True)
    cancel = _button(_("Cancel"), lambda: None)
    buttons = (confirm, cancel)

    def show(result: ProgrammeAnswer) -> None:
        _clear(box)
        _fill(box, result, tz, actions, now)

    def cancelled() -> None:
        row.set_visible(False)
        box.append(_label(_("Cancelled. Nothing was saved."), "erm-station-meta"))

    confirm.connect("clicked", lambda _b: _confirm_clicked(ans, actions, buttons, show))
    cancel.connect("clicked", lambda _b: _cancel_clicked(buttons, cancelled))
    row.append(confirm)
    row.append(cancel)
    box.append(row)


def _confirm_clicked(ans: ProgrammeAnswer, actions: ProgrammeCardActions, buttons, show) -> None:
    for b in buttons:
        b.set_sensitive(False)
    result = actions.confirm(ans)
    if result is None:                   # not saved (the error is shown): try again or cancel
        for b in buttons:
            b.set_sensitive(True)
        return
    show(result)


def _cancel_clicked(buttons, cancelled) -> None:
    for b in buttons:
        b.set_sensitive(False)
    cancelled()


def _undo_clicked(btn: Gtk.Button, ans: ProgrammeAnswer, actions: ProgrammeCardActions, *,
                  disable: list | tuple = (), on_stale: Callable[[], None] | None = None) -> None:
    result = actions.undo_answer(ans)
    if result:
        btn.set_label(_("Undone"))
        btn.set_sensitive(False)
        for other in disable:
            other.set_sensitive(False)
    elif result is False:
        btn.set_sensitive(False)
        if on_stale is not None:
            on_stale()


def _assumed(box: Gtk.Box, ans: ProgrammeAnswer) -> None:
    fields = [_(ASSUMED_LABELS[k]) for k in ans.assumed if k in ASSUMED_LABELS]
    if fields:
        lbl = _label(_("Assumed: {0} — please check.").format(", ".join(fields)), "erm-tag-badge", "warn",
                     wrap=False)
        lbl.set_halign(Gtk.Align.START)
        box.append(lbl)


def _chips(items: list[tuple[str, Callable[[], None]]]) -> Gtk.Widget:
    flow = Gtk.FlowBox()
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_max_children_per_line(3)
    flow.set_row_spacing(6)
    flow.set_column_spacing(6)
    for text, cb in items[:12]:
        btn = Gtk.Button()
        lbl = _label(text, wrap=False)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(40)
        btn.set_child(lbl)
        btn.add_css_class("erm-ask-action-chip")
        btn.set_focus_on_click(False)
        btn.connect("clicked", lambda _b, c=cb: c())
        flow.append(btn)
    return flow


def _search(box: Gtk.Box, ans: ProgrammeAnswer, tz: _dt.tzinfo, actions: ProgrammeCardActions,
            now: Callable[[], float]) -> None:
    res = ans.search
    hits = res.hits if res else []
    summary = _("{0} programmes").format(len(hits)) if hits else _("No matching programmes found.")
    if res and res.searched:
        summary += " · " + _("{0} stations searched").format(res.searched)
    if res and res.skipped:
        summary += " · " + _("{0} more left out (limit per question)").format(res.skipped)
    box.append(_label(summary, "erm-station-meta"))
    _assumed(box, ans)
    ranked = sorted((h for h in hits if h.rank), key=lambda h: h.rank)
    today = _dt.datetime.fromtimestamp(now(), tz).date()
    if ranked:
        box.append(_label(_("Best matches"), "erm-section-title", wrap=False))
        for h in ranked:
            box.append(_hit_row(h, tz, actions, now, show_day=True, today=today))
    shown = 0
    day = None
    more = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    more.set_visible(False)
    for h in hits:
        if h.rank:
            continue
        target = box if shown < MAX_ROWS_SHOWN else more
        d = _dt.datetime.fromtimestamp(h.item.start_utc, tz).date()
        if d != day:
            day = d
            target.append(_label(day_label(d, today) if (d - today).days < 2 else format_date(h.item.start_utc, tz),
                                 "erm-section-title", wrap=False))
        target.append(_hit_row(h, tz, actions, now))
        shown += 1
    if shown > MAX_ROWS_SHOWN:
        btn = Gtk.Button(label=_("Show all ({0})").format(shown))
        btn.add_css_class("erm-btn")
        btn.set_halign(Gtk.Align.START)
        btn.connect("clicked", lambda b: (more.set_visible(True), b.set_visible(False)))
        box.append(btn)
        box.append(more)
    if res and res.sources:
        box.append(_label(source_line(", ".join(res.sources)), "erm-attribution"))
    if ans.podcast_hits:
        box.append(_label(_("Podcasts (where available)"), "erm-section-title", wrap=False))
        kind_labels = {
            "live": _("Live now"),
            "pending": _("Upcoming live"),
            "scheduled": _("Scheduled"),
            "trailer": _("Preview / trailer"),
        }
        for p in ans.podcast_hits[:15]:
            kind_txt = kind_labels.get(p.kind, p.kind)
            when_txt = f" · {p.scheduled_at[:10]}" if p.scheduled_at else ""
            box.append(_label(f"[{kind_txt}] {p.show_title}{when_txt}", "erm-station-meta"))
            box.append(_label(p.title, "erm-title"))
            if p.summary:
                box.append(_label(p.summary, "erm-station-meta", lines=2))


def _hit_row(h: ProgrammeHit, tz: _dt.tzinfo, actions: ProgrammeCardActions, now: Callable[[], float], *,
             show_day: bool = False, today: _dt.date | None = None) -> Gtk.Widget:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    row.add_css_class("erm-row")
    it = h.item
    when = f"{format_time(it.start_utc, tz)}–{format_time(it.end_utc, tz)}"
    if show_day and today is not None:
        d = _dt.datetime.fromtimestamp(it.start_utc, tz).date()
        when = f"{day_label(d, today) if (d - today).days < 2 else format_date(it.start_utc, tz)}\n{when}"
    t = _label(when, "erm-sched-time", wrap=False)
    t.set_valign(Gtk.Align.START)
    row.append(t)
    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    col.set_hexpand(True)
    col.append(_label(it.title, "erm-station-name"))
    meta = h.station_name + (f" · {it.subtitle}" if it.subtitle else "")
    col.append(_label(meta, "erm-station-meta", lines=1))
    if h.reason:
        col.append(_label(h.reason, "erm-tag-badge", wrap=True))
    if it.description:
        col.append(_label(it.description, "erm-station-meta", lines=2))
    row.append(col)
    btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    btns.set_valign(Gtk.Align.START)
    on_air = it.on_air(now())
    if it.start_utc > now() + 30:
        holder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        _fill_schedule(holder, h, actions)
        btns.append(holder)
    btns.append(_button(_("Programme…"), lambda: actions.open_programme(h)))
    if on_air and actions.can_play(h):
        btns.append(_button(_("Play now"), lambda: actions.play_hit(h), accent=True))
    row.append(btns)
    return row


def _fill_schedule(holder: Gtk.Box, h: ProgrammeHit, actions: ProgrammeCardActions) -> None:
    child = holder.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        holder.remove(child)
        child = nxt

    def schedule() -> None:
        result = actions.schedule_hit(h)
        if result is None:
            return
        holder_clear_and_undo(result)

    def holder_clear_and_undo(result: HitSchedule) -> None:
        c = holder.get_first_child()
        while c is not None:
            n = c.get_next_sibling()
            holder.remove(c)
            c = n
        if result.mode == "existing":
            # Scheduled before (e.g. in the Programme dialog): nothing changed here, so no Undo.
            holder.append(_label("✓ " + _("Already scheduled"), "erm-station-meta", wrap=False))
            return
        holder.append(_label("✓ " + _("Scheduled"), "erm-station-meta", wrap=False))

        def undo() -> None:
            # A start deleted or changed elsewhere meanwhile is left alone; either way the row offers
            # "Schedule" again, which then reports what is there now.
            actions.undo_hit(result)
            _fill_schedule(holder, h, actions)

        holder.append(_button(_("Undo"), undo))

    holder.append(_button(_("Schedule"), schedule, accent=True))
