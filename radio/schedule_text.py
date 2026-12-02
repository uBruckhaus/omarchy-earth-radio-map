"""Translated labels for scheduled starts (dates, relative times, repeat and stop badges)."""

from __future__ import annotations

import datetime as _dt

from .i18n import N_, _
from .schedules import Recurrence, ScheduleEntry, kind_days, local_zone

WEEKDAYS = (N_("Mon"), N_("Tue"), N_("Wed"), N_("Thu"), N_("Fri"), N_("Sat"), N_("Sun"))
MONTHS = (
    N_("Jan"), N_("Feb"), N_("Mar"), N_("Apr"), N_("May"), N_("Jun"),
    N_("Jul"), N_("Aug"), N_("Sep"), N_("Oct"), N_("Nov"), N_("Dec"),
)
KIND_LABELS = {
    "once": N_("Once"),
    "daily": N_("Daily"),
    "weekdays": N_("Weekdays"),
    "weekends": N_("Weekends"),
    "weekly": N_("Weekly"),
}
STATUS_LABELS = {
    "played": N_("Played"),
    "missed": N_("Missed"),
    "error": N_("Error"),
    "skipped": N_("Skipped"),
}
STOP_CHOICES = (0, 15, 30, 45, 60, 90, 120, 180)


def local_dt(epoch: int, tz: _dt.tzinfo | None = None) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(int(epoch), tz or local_zone())


def weekday_name(iso_day: int) -> str:
    return _(WEEKDAYS[(iso_day - 1) % 7])


def format_date(epoch: int, tz: _dt.tzinfo | None = None) -> str:
    """"Wed 3 Dec" in the interface language."""
    d = local_dt(epoch, tz)
    return _("{wd} {d} {mon}").format(wd=weekday_name(d.isoweekday()), d=d.day, mon=_(MONTHS[d.month - 1]))


def format_time(epoch: int, tz: _dt.tzinfo | None = None) -> str:
    return local_dt(epoch, tz).strftime("%H:%M")


def format_when(epoch: int, tz: _dt.tzinfo | None = None) -> str:
    """"Wed 3 Dec, 07:00"."""
    return _("{date}, {time}").format(date=format_date(epoch, tz), time=format_time(epoch, tz))


def format_short_when(epoch: int, tz: _dt.tzinfo | None = None) -> str:
    """"Wed 07:00" (the bar tooltip style)."""
    d = local_dt(epoch, tz)
    return f"{weekday_name(d.isoweekday())} {d.strftime('%H:%M')}"


def format_relative(seconds: int) -> str:
    """"in 2 h 10 min" for a start ``seconds`` from now."""
    if seconds < 60:
        return _("in less than a minute") if seconds > 0 else _("now")
    minutes = (seconds + 59) // 60
    if minutes < 60:
        return _("in {0} min").format(minutes)
    hours, mins = divmod(minutes, 60)
    if hours < 48:
        return _("in {0} h {1} min").format(hours, mins) if mins else _("in {0} h").format(hours)
    days, hours = divmod(hours, 24)
    return _("in {0} d {1} h").format(days, hours) if hours else _("in {0} d").format(days)


def day_group(epoch: int, now: int, tz: _dt.tzinfo | None = None) -> str:
    """"today", "tomorrow" or "later" for a pending start."""
    tz = tz or local_zone()
    today = local_dt(now, tz).date()
    day = local_dt(epoch, tz).date()
    if day <= today:
        return "today"
    if day == today + _dt.timedelta(days=1):
        return "tomorrow"
    return "later"


def repeat_label(rec: Recurrence) -> str:
    if rec.kind == "weekly":
        days = sorted(kind_days("weekly", rec.days_of_week))
        return ", ".join(weekday_name(d) for d in days) or _(KIND_LABELS["weekly"])
    return _(KIND_LABELS.get(rec.kind, KIND_LABELS["once"]))


def duration_label(minutes: int) -> str:
    if minutes <= 0:
        return _("Don't stop")
    return _("Stop after {0} min").format(minutes)


def status_label(status: str) -> str:
    return _(STATUS_LABELS[status]) if status in STATUS_LABELS else ""


def entry_title(entry: ScheduleEntry) -> str:
    return entry.station.display_name
