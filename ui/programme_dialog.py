"""Programme dialog for one station (SPEC §6).

Station header, day switcher (Today, Tomorrow, … as far as the provider's data goes, at most 7 days),
a Now card with progress, the list of programmes (local HH:MM–HH:MM, title, two-line description that
expands on click) and per future programme a clock toggle "Start at this time" that creates or removes
a ``source: "programme"`` scheduled start. Footer: "Stop when the programme ends" (remembered in the
settings, default off), the source line ("Programme data: ARD (WDR)"), Refresh, "Open schedule".
No guide -> "Schedule a start…" + "Open website"; errors -> message + Retry.

Guide data is fetched on a background thread (``run_async``) and shown on the GTK main loop; remote
text is always plain text (``set_text``), never markup. The decisions live in :class:`ProgrammeModel`
(no GTK) so they are unit-tested without a window."""

from __future__ import annotations

import datetime as _dt
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from radio.i18n import _
from radio.programme import DayGuide, ProgrammeItem, ProgrammeService
from radio.schedule_text import MONTHS, format_time, weekday_name
from radio.schedules import (
    MAX_DURATION_MIN, ProgrammeRef, Recurrence, ScheduleEntry, ScheduleError, ScheduleStore, local_zone,
)
from radio.station import RadioStation, is_safe_stream_url

STOP_AT_END_KEY = "programme_stop_at_end"
CLOCK_GLYPH = "\U000F0150"
MAX_ROWS = 160


def run_async(func: Callable[[], Any], done: Callable[[Any, BaseException | None], None]) -> None:
    """``func()`` on a daemon thread, ``done(result, error)`` on the GTK main loop."""

    def work() -> None:
        try:
            result, error = func(), None
        except Exception as err:  # noqa: BLE001
            result, error = None, err
        GLib.idle_add(lambda: (done(result, error), False)[1])

    threading.Thread(target=work, name="erm-programme", daemon=True).start()


def day_label(day: _dt.date, today: _dt.date) -> str:
    if day == today:
        return _("Today")
    if day == today + _dt.timedelta(days=1):
        return _("Tomorrow")
    return _("{wd} {d} {mon}").format(wd=weekday_name(day.isoweekday()), d=day.day, mon=_(MONTHS[day.month - 1]))


def source_line(label: str) -> str:
    return _("Programme data: {source}").format(source=label) if label else ""


def collapse_description(text: str) -> str:
    """Single-paragraph preview for a collapsed two-line label: GTK4/Pango's
    ``set_lines(2)`` limits lines per paragraph, so ``\\n`` lines would otherwise stay expanded."""
    if "\n" not in text and "\r" not in text:
        return text
    return " · ".join(line.strip() for line in text.splitlines() if line.strip())


class ProgrammeModel:
    """The dialog's decisions without GTK: days, Now/upcoming split, progress, start toggles."""

    def __init__(self, *, station: RadioStation, service: ProgrammeService, store: ScheduleStore,
                 tz: _dt.tzinfo | None = None, clock: Callable[[], float] = time.time) -> None:
        self.station = station
        self.service = service
        self.store = store
        self.tz = tz or local_zone()
        self.clock = clock
        self.source = service.source_for(station)

    @property
    def has_source(self) -> bool:
        return self.source is not None

    def today(self) -> _dt.date:
        return _dt.datetime.fromtimestamp(self.clock(), self.tz).date()

    def days(self, guide: DayGuide | None) -> list[_dt.date]:
        n = guide.days if guide is not None else (self.service.days_for(self.source) if self.source else 1)
        today = self.today()
        return [today + _dt.timedelta(days=i) for i in range(max(1, min(7, n)))]

    def load(self, day: _dt.date, *, refresh: bool = False) -> DayGuide:
        """Blocking (network): call it on a worker thread."""
        return self.service.guide(self.station, day, refresh=refresh)

    def split(self, items: list[ProgrammeItem]) -> tuple[list[ProgrammeItem], ProgrammeItem | None,
                                                         list[ProgrammeItem]]:
        """(earlier, now, upcoming) for the current time."""
        now = self.clock()
        earlier = [i for i in items if i.end_utc <= now]
        on_air = next((i for i in items if i.on_air(now)), None)
        upcoming = [i for i in items if i.start_utc > now]
        return earlier, on_air, upcoming

    def progress(self, item: ProgrammeItem) -> float:
        span = max(1, item.end_utc - item.start_utc)
        return max(0.0, min(1.0, (self.clock() - item.start_utc) / span))

    def scheduled(self, item: ProgrammeItem) -> ScheduleEntry | None:
        return self.store.find_programme_entry(item.provider, item.id, station_uuid=self.station.uuid,
                                               enabled_only=True)

    def can_schedule(self, item: ProgrammeItem) -> bool:
        return item.start_utc > self.clock() + 30

    def schedule(self, item: ProgrammeItem, *, stop_at_end: bool) -> ScheduleEntry:
        """The ``source: "programme"`` start (raises ScheduleError); a switched-off start for this
        programme is switched on again instead of adding a second one."""
        ref = ProgrammeRef.create(provider=item.provider, id=item.id, title=item.title,
                                  start_at=item.start_utc, end_at=item.end_utc)
        duration = min(MAX_DURATION_MIN, max(1, item.duration_min)) if stop_at_end else 0
        entry, _mode = self.store.schedule_programme(station=self.station, programme=ref,
                                                     recurrence=Recurrence.once(item.start_utc, self.tz),
                                                     label=item.title, duration_min=duration, source="programme")
        return entry

    def unschedule(self, item: ProgrammeItem) -> bool:
        entry = self.scheduled(item)
        return entry is not None and self.store.delete_entry(entry.id) is not None


def run_guarded(toast: Callable[..., None], func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a schedule change from a click: a ScheduleError or a file error becomes a toast (None),
    never an exception in a GTK callback. Keyword arguments are passed through."""
    try:
        return func(*args, **kwargs)
    except ScheduleError as err:
        toast(_("This programme cannot be scheduled: {reason}").format(reason=_error_text(err)), 3200)
    except (TimeoutError, OSError):
        toast(_("Could not save the schedule. Please try again."))
    return None


class ProgrammeDialog(Gtk.Window):
    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        station: RadioStation,
        on_schedule_start: Callable[[RadioStation], None],
        on_open_website: Callable[[RadioStation], None] | None = None,
        on_open_schedule: Callable[[], None] | None = None,
        service: ProgrammeService | None = None,
        store: ScheduleStore | None = None,
        settings: Any = None,
        tz: _dt.tzinfo | None = None,
        clock: Callable[[], float] = time.time,
        async_runner: Callable = run_async,
        on_scheduled: Callable[[ScheduleEntry], None] | None = None,
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title=_("Programme"))
        self.add_css_class("erm-window")
        self._station = station
        self._on_schedule_start = on_schedule_start
        self._on_open_website = on_open_website
        self._on_open_schedule = on_open_schedule
        self._settings = settings
        self._run = async_runner
        self._on_scheduled = on_scheduled
        self._model = (ProgrammeModel(station=station, service=service, store=store, tz=tz, clock=clock)
                       if service is not None and store is not None else None)
        self._guide: DayGuide | None = None
        self._day: _dt.date | None = None
        self._gen = 0
        self._closed = False
        self._expanded: set[str] = set()
        self._show_earlier = False
        self._tick_id = 0
        self._now_bar = None
        has_guide = self._model is not None and self._model.has_source
        self.set_default_size(560 if has_guide else 440, 640 if has_guide else -1)
        self.set_resizable(has_guide)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        hdr = Gtk.Label(label="")
        hdr.set_text(station.display_name)
        hdr.add_css_class("erm-title")
        hdr.set_xalign(0.0)
        hdr.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(hdr)
        if station.location_label:
            sub = Gtk.Label(label="")
            sub.set_text(station.location_label)
            sub.add_css_class("erm-station-meta")
            sub.set_xalign(0.0)
            box.append(sub)

        self._days_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        days_scroll = Gtk.ScrolledWindow()
        days_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        days_scroll.set_child(self._days_box)
        days_scroll.set_hexpand(True)
        day_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        day_row.append(days_scroll)
        self._refresh_btn = Gtk.Button(label=_("Refresh"))
        self._refresh_btn.add_css_class("erm-btn")
        self._refresh_btn.set_tooltip_text(_("Load the programme again"))
        self._refresh_btn.connect("clicked", lambda _b: self._load(self._day, refresh=True))
        day_row.append(self._refresh_btn)
        self._day_row = day_row
        day_row.set_visible(has_guide)
        box.append(day_row)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.add_named(self._build_loading(), "loading")
        self._stack.add_named(self._build_none(), "none")
        self._error_lbl = Gtk.Label(label="")
        self._stack.add_named(self._build_error(), "error")
        self._empty_lbl = Gtk.Label(label=_("No programmes listed for this day."))
        self._empty_lbl.add_css_class("erm-station-meta")
        self._empty_lbl.set_wrap(True)
        self._stack.add_named(self._empty_lbl, "empty")
        self._list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(self._list)
        scroll.set_vexpand(True)
        self._stack.add_named(scroll, "list")
        box.append(self._stack)

        self._msg = Gtk.Label(label="")
        self._msg.add_css_class("erm-err-text")
        self._msg.set_xalign(0.0)
        self._msg.set_wrap(True)
        self._msg.set_visible(False)
        box.append(self._msg)

        self._stop_check = Gtk.CheckButton(label=_("Stop when the programme ends"))
        self._stop_check.set_active(bool(settings.get(STOP_AT_END_KEY, False)) if settings is not None else False)
        self._stop_check.connect("toggled", self._on_stop_toggled)
        self._stop_check.set_visible(has_guide)
        box.append(self._stop_check)

        self._source_lbl = Gtk.Label(label="")
        self._source_lbl.add_css_class("erm-attribution")
        self._source_lbl.set_xalign(0.0)
        self._source_lbl.set_wrap(True)
        self._source_lbl.set_visible(False)
        box.append(self._source_lbl)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if on_open_schedule is not None:
            open_btn = Gtk.Button(label=_("Open schedule"))
            open_btn.add_css_class("erm-btn")
            open_btn.connect("clicked", lambda _b: (self.close(), on_open_schedule()))
            footer.append(open_btn)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        footer.append(spacer)
        close_btn = Gtk.Button(label=_("Close"))
        close_btn.add_css_class("erm-btn")
        close_btn.connect("clicked", lambda _b: self.close())
        footer.append(close_btn)
        box.append(footer)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("close-request", self._on_close)
        self.set_child(box)

        if has_guide:
            self._source_lbl.set_text(source_line(self._model.source.source_label))
            self._source_lbl.set_visible(True)
            self._day = self._model.today()
            self._rebuild_days()
            self._load(self._day)
        else:
            self._stack.set_visible_child_name("none")

    @property
    def station(self) -> RadioStation:
        return self._station

    @property
    def model(self) -> ProgrammeModel | None:
        return self._model

    # -- states --------------------------------------------------------------------------------------
    def _build_loading(self) -> Gtk.Widget:
        b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        b.set_valign(Gtk.Align.CENTER)
        b.set_halign(Gtk.Align.CENTER)
        spin = Gtk.Spinner()
        spin.start()
        b.append(spin)
        lbl = Gtk.Label(label=_("Loading programme…"))
        lbl.add_css_class("erm-station-meta")
        b.append(lbl)
        return b

    def _build_none(self) -> Gtk.Widget:
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        msg = Gtk.Label(label=_("No programme guide found for this station."))
        msg.add_css_class("erm-station-name")
        msg.set_xalign(0.0)
        msg.set_wrap(True)
        msg.set_margin_top(8)
        b.append(msg)
        hint = Gtk.Label(label=_("You can still start it at a time you choose."))
        hint.add_css_class("erm-station-meta")
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        b.append(hint)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_top(6)
        sched_btn = Gtk.Button(label=_("Schedule a start…"))
        sched_btn.add_css_class("erm-btn")
        sched_btn.add_css_class("accent")
        sched_btn.connect("clicked", lambda _b: (self.close(), self._on_schedule_start(self._station)))
        row.append(sched_btn)
        if self._on_open_website is not None and is_safe_stream_url(self._station.homepage):
            web_btn = Gtk.Button(label=_("Open website"))
            web_btn.add_css_class("erm-btn")
            web_btn.connect("clicked", lambda _b: self._on_open_website(self._station))
            row.append(web_btn)
        b.append(row)
        return b

    def _build_error(self) -> Gtk.Widget:
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        b.set_valign(Gtk.Align.CENTER)
        self._error_lbl.set_text(_("The programme could not be loaded."))
        self._error_lbl.add_css_class("erm-station-name")
        self._error_lbl.set_wrap(True)
        b.append(self._error_lbl)
        retry = Gtk.Button(label=_("Retry"))
        retry.add_css_class("erm-btn")
        retry.set_halign(Gtk.Align.CENTER)
        retry.connect("clicked", lambda _b: self._load(self._day, refresh=True))
        b.append(retry)
        return b

    # -- loading --------------------------------------------------------------------------------------
    def _rebuild_days(self) -> None:
        child = self._days_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._days_box.remove(child)
            child = nxt
        today = self._model.today()
        first = None
        for day in self._model.days(self._guide):
            btn = Gtk.ToggleButton(label=day_label(day, today))
            btn.add_css_class("erm-chip")
            if first is None:
                first = btn
            else:
                btn.set_group(first)
            btn.set_active(day == self._day)
            btn.connect("toggled", self._on_day_toggled, day)
            self._days_box.append(btn)

    def _on_day_toggled(self, btn: Gtk.ToggleButton, day: _dt.date) -> None:
        if btn.get_active() and day != self._day:
            self._show_earlier = False
            self._load(day)

    def _load(self, day: _dt.date | None, *, refresh: bool = False) -> None:
        if self._model is None or day is None or self._closed:
            return
        self._day = day
        self._gen += 1
        gen = self._gen
        self._msg.set_visible(False)
        self._stack.set_visible_child_name("loading")
        self._refresh_btn.set_sensitive(False)
        model = self._model
        self._run(lambda: model.load(day, refresh=refresh), lambda res, err: self._loaded(gen, res, err))

    def _loaded(self, gen: int, guide: DayGuide | None, error: BaseException | None) -> None:
        if self._closed or gen != self._gen:
            return
        self._refresh_btn.set_sensitive(True)
        if error is not None or guide is None:
            guide = DayGuide("error", [], self._model.source.source_label, 1, str(error or ""))
        days_before = len(self._model.days(self._guide))
        self._guide = guide
        if len(self._model.days(guide)) != days_before:
            self._rebuild_days()
        if guide.state == "error":
            self._stack.set_visible_child_name("error")
        elif guide.state == "none" and self._day == self._model.today():
            self._day_row.set_visible(False)
            self._stop_check.set_visible(False)
            self._source_lbl.set_visible(False)     # nothing shown, so no source either
            self._stack.set_visible_child_name("none")
        elif not guide.items:
            self._stack.set_visible_child_name("empty")
        else:
            self._render()
        if guide.source_label and self._source_lbl.get_visible():
            self._source_lbl.set_text(source_line(guide.source_label))
        self._ensure_tick()

    # -- list -----------------------------------------------------------------------------------------
    def _render(self) -> None:
        child = self._list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list.remove(child)
            child = nxt
        self._now_bar = None
        items = self._guide.items if self._guide else []
        earlier, on_air, upcoming = self._model.split(items)
        if earlier and (on_air is not None or upcoming):
            toggle = Gtk.Button(label=(_("Hide earlier programmes") if self._show_earlier
                                       else _("Show earlier programmes ({0})").format(len(earlier))))
            toggle.add_css_class("erm-btn")
            toggle.add_css_class("flat")
            toggle.set_halign(Gtk.Align.START)
            toggle.connect("clicked", self._on_toggle_earlier)
            self._list.append(toggle)
            if self._show_earlier:
                for it in earlier[-MAX_ROWS:]:
                    self._list.append(self._row(it, past=True))
        elif earlier:
            for it in earlier[-MAX_ROWS:]:
                self._list.append(self._row(it, past=True))
        if on_air is not None:
            self._list.append(self._now_card(on_air))
        if upcoming and on_air is not None:
            head = Gtk.Label(label=_("Later"))
            head.add_css_class("erm-section-title")
            head.set_xalign(0.0)
            self._list.append(head)
        for it in upcoming[:MAX_ROWS]:
            self._list.append(self._row(it))
        self._stack.set_visible_child_name("list")

    def _on_toggle_earlier(self, _b) -> None:
        self._show_earlier = not self._show_earlier
        self._render()

    def _times(self, it: ProgrammeItem) -> str:
        return f"{format_time(it.start_utc, self._model.tz)}–{format_time(it.end_utc, self._model.tz)}"

    def _text_block(self, box: Gtk.Box, it: ProgrammeItem) -> None:
        title = Gtk.Label(label="")
        title.set_text(it.title)
        title.add_css_class("erm-station-name")
        title.set_xalign(0.0)
        title.set_wrap(True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.append(title)
        if it.subtitle:
            sub = Gtk.Label(label="")
            sub.set_text(it.subtitle)
            sub.add_css_class("erm-station-meta")
            sub.set_xalign(0.0)
            sub.set_wrap(True)
            box.append(sub)
        if it.description:
            desc = Gtk.Label(label="")
            desc.add_css_class("erm-station-meta")
            desc.set_xalign(0.0)
            desc.set_wrap(True)
            desc.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            desc.set_cursor_from_name("pointer")
            self._set_expanded(desc, it.description, it.id in self._expanded)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, d=desc, t=it.description, i=it.id: self._toggle_expand(d, t, i))
            desc.add_controller(click)
            desc.set_tooltip_text(_("Click to show more or less"))
            box.append(desc)

    @staticmethod
    def _set_expanded(label: Gtk.Label, text: str, expanded: bool) -> None:
        label.set_text(text if expanded else collapse_description(text))
        label.set_lines(-1 if expanded else 2)
        label.set_ellipsize(Pango.EllipsizeMode.NONE if expanded else Pango.EllipsizeMode.END)

    def _toggle_expand(self, label: Gtk.Label, text: str, item_id: str) -> None:
        if item_id in self._expanded:
            self._expanded.discard(item_id)
        else:
            self._expanded.add(item_id)
        self._set_expanded(label, text, item_id in self._expanded)

    def _now_card(self, it: ProgrammeItem) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("erm-card")
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        badge = Gtk.Label(label=_("Now"))
        badge.add_css_class("erm-tag-badge")
        top.append(badge)
        when = Gtk.Label(label=self._times(it))
        when.add_css_class("erm-sched-time")
        top.append(when)
        card.append(top)
        self._text_block(card, it)
        bar = Gtk.ProgressBar()
        bar.add_css_class("erm-ask-progress")
        bar.set_fraction(self._model.progress(it))
        card.append(bar)
        self._now_bar = (bar, it)
        return card

    def _row(self, it: ProgrammeItem, *, past: bool = False) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.add_css_class("erm-row")
        row.add_css_class("erm-sched-row")
        if past:
            row.add_css_class("off")
        when = Gtk.Label(label=self._times(it))
        when.add_css_class("erm-sched-time")
        when.set_valign(Gtk.Align.START)
        when.set_xalign(0.0)
        row.append(when)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_hexpand(True)
        self._text_block(text, it)
        row.append(text)
        if not past and self._model.can_schedule(it):
            tog = Gtk.ToggleButton(label=CLOCK_GLYPH)
            tog.add_css_class("erm-icon-btn")
            tog.add_css_class("erm-clock-toggle")
            tog.set_valign(Gtk.Align.START)
            tog.set_tooltip_text(_("Start at this time"))
            tog.update_property([Gtk.AccessibleProperty.LABEL], [_("Start at this time")])
            tog.set_active(self._model.scheduled(it) is not None)
            tog.connect("toggled", self._on_clock_toggled, it)
            row.append(tog)
        return row

    def _on_clock_toggled(self, tog: Gtk.ToggleButton, it: ProgrammeItem) -> None:
        if getattr(tog, "_erm_reverting", False):
            return
        self._msg.set_visible(False)
        if tog.get_active():
            try:
                entry = self._model.schedule(it, stop_at_end=self._stop_check.get_active())
            except ScheduleError as err:
                self._revert(tog, False)
                self._show_msg(_("This programme cannot be scheduled: {reason}").format(reason=_error_text(err)))
                return
            except OSError:
                self._revert(tog, False)
                self._show_msg(_("The schedule could not be saved."))
                return
            if self._on_scheduled is not None:
                self._on_scheduled(entry)
        else:
            try:
                self._model.unschedule(it)
            except OSError:
                self._revert(tog, True)
                self._show_msg(_("The schedule could not be saved."))

    @staticmethod
    def _revert(tog: Gtk.ToggleButton, active: bool) -> None:
        tog._erm_reverting = True
        tog.set_active(active)
        tog._erm_reverting = False

    def _show_msg(self, text: str) -> None:
        self._msg.set_text(text)
        self._msg.set_visible(True)

    def _on_stop_toggled(self, check: Gtk.CheckButton) -> None:
        if self._settings is not None:
            self._settings.set(STOP_AT_END_KEY, bool(check.get_active()))

    # -- clock ----------------------------------------------------------------------------------------
    def _ensure_tick(self) -> None:
        if not self._tick_id and not self._closed:
            self._tick_id = GLib.timeout_add_seconds(30, self._tick)

    def _tick(self) -> bool:
        if self._closed:
            self._tick_id = 0
            return False
        if self._guide is not None and self._guide.items and self._day == self._model.today():
            _earlier, on_air, _upcoming = self._model.split(self._guide.items)
            shown = self._now_bar[1].id if self._now_bar is not None else None
            if (on_air.id if on_air is not None else None) != shown:
                self._render()                       # the next programme has started
            elif self._now_bar is not None:
                self._now_bar[0].set_fraction(self._model.progress(self._now_bar[1]))
        return True

    def _on_close(self, *_a) -> bool:
        self._closed = True
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
        return False

    def _on_key(self, _c, keyval: int, _code: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False


def _error_text(err: ScheduleError) -> str:
    return {
        "past": _("it has already started"),
        "full": _("there are too many scheduled starts"),
        "station": _("the station cannot be scheduled"),
    }.get(err.code, _("invalid time"))
