"""Modal editor for one scheduled start (new, "Schedule start…" prefilled, or Edit)."""

from __future__ import annotations

import datetime as _dt
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from radio.i18n import _
from radio.schedule_text import (
    KIND_LABELS,
    STOP_CHOICES,
    format_date,
    format_relative,
    format_when,
    weekday_name,
)
from radio.schedules import (
    KINDS,
    MAX_DURATION_MIN,
    MAX_LABEL,
    Recurrence,
    ScheduleEntry,
    ScheduleError,
    ScheduleStore,
    resolve_local,
)
from radio.station import RadioStation

from .input_guard import guard_text_field

MAX_PICKER_ROWS = 8


def default_start(now: int, tz: _dt.tzinfo) -> _dt.datetime:
    """The next full hour at least 10 minutes away."""
    local = _dt.datetime.fromtimestamp(now + 600, tz)
    return (local + _dt.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)


class ScheduleDraft:
    """The editor's form values and their validation, without any widgets (unit tested)."""

    def __init__(self, *, store: ScheduleStore, tz: _dt.tzinfo, station: RadioStation | None,
                 entry: ScheduleEntry | None = None, start_at: int | None = None, duration_min: int = 0,
                 streaming_uri: str = "", streaming_title: str = "", streaming_provider: str = "") -> None:
        self.store = store
        self.tz = tz
        self.entry = entry
        now = store.now()
        start = default_start(now, tz)
        self.station = entry.station if entry is not None else station
        self.streaming_uri = entry.streaming_uri if entry is not None else streaming_uri
        self.streaming_title = entry.streaming_title if entry is not None else streaming_title
        self.streaming_provider = entry.streaming_provider if entry is not None else streaming_provider
        self.kind = "once"
        self.date = start.date()
        self.hour, self.minute = start.hour, start.minute
        self.days: set[int] = set()
        self.duration_min = 0
        self.label = ""
        if entry is None and start_at:
            # prefill from Ask AI ("Schedule a start…" after a request the app could not finish)
            local = _dt.datetime.fromtimestamp(start_at, tz)
            self.date = local.date()
            self.hour, self.minute = local.hour, local.minute
            self.duration_min = max(0, int(duration_min or 0))
        if entry is not None:
            rec = entry.recurrence
            self.kind = rec.kind
            if rec.kind == "once":
                local = _dt.datetime.fromtimestamp(rec.start_at, tz)
                self.date = local.date()
                self.hour, self.minute = local.hour, local.minute
            else:
                hh, mm = rec.local_time.split(":")
                self.hour, self.minute = int(hh), int(mm)
                self.days = set(rec.days_of_week)
            self.duration_min = entry.duration_min
            self.label = entry.label

    def recurrence(self) -> Recurrence:
        if self.kind == "once":
            return Recurrence.once(resolve_local(self.date, self.hour, self.minute, self.tz), self.tz)
        return Recurrence.repeating(self.kind, f"{self.hour:02d}:{self.minute:02d}", sorted(self.days), self.tz)

    def unchanged_once(self) -> bool:
        return self.entry is not None and self.kind == "once" and self.recurrence() == self.entry.recurrence

    def validate(self) -> tuple[int, str]:
        """(next start epoch, "") or (0, error text)."""
        if self.station is None:
            return 0, _("Choose a station.")
        if self.kind == "weekly" and not self.days:
            return 0, _("Choose at least one day.")
        rec = self.recurrence()
        epoch = self.store.preview_fire(rec)
        if self.kind == "once" and epoch <= self.store.now():
            return 0, _("Pick a time in the future.")
        if epoch <= 0:
            return 0, _("Pick a time in the future.")
        return epoch, ""

    def summary(self) -> str:
        epoch, err = self.validate()
        if err:
            return err
        return _("Starts {0} — {1}").format(format_when(epoch, self.tz), format_relative(epoch - self.store.now()))

    def conflicts(self) -> list[ScheduleEntry]:
        epoch, err = self.validate()
        if err:
            return []
        return self.store.conflicts(epoch, exclude_id=self.entry.id if self.entry else "")

    def save(self) -> ScheduleEntry:
        epoch, err = self.validate()
        if err:
            raise ScheduleError("time", err)
        rec = self.recurrence()
        if self.entry is None:
            return self.store.create_entry(
                station=self.station,
                recurrence=rec,
                label=self.label,
                duration_min=self.duration_min,
                source="manual",
                streaming_uri=self.streaming_uri,
                streaming_title=self.streaming_title,
                streaming_provider=self.streaming_provider,
            )
        keep_programme = rec == self.entry.recurrence
        return self.store.update_entry(
            self.entry.id,
            station=self.station,
            recurrence=rec,
            label=self.label,
            duration_min=self.duration_min,
            enabled=True,
            programme=True if keep_programme else None,
            streaming_uri=self.streaming_uri,
            streaming_title=self.streaming_title,
            streaming_provider=self.streaming_provider,
        )


class ScheduleEditor(Gtk.Window):
    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        store: ScheduleStore,
        tz: _dt.tzinfo,
        station: RadioStation | None = None,
        entry: ScheduleEntry | None = None,
        search_stations: Callable[[str], list[RadioStation]],
        on_saved: Callable[[ScheduleEntry, bool], None],
        start_at: int | None = None,
        duration_min: int = 0,
        streaming_uri: str = "",
        streaming_title: str = "",
        streaming_provider: str = "",
    ) -> None:
        title = _("Edit scheduled start") if entry is not None else _("Schedule a start")
        super().__init__(transient_for=parent, modal=True, title=title)
        self.add_css_class("erm-window")
        self.set_default_size(460, -1)
        self.set_resizable(False)
        self._draft = ScheduleDraft(
            store=store,
            tz=tz,
            station=station,
            entry=entry,
            start_at=start_at,
            duration_min=duration_min,
            streaming_uri=streaming_uri,
            streaming_title=streaming_title,
            streaming_provider=streaming_provider,
        )
        self._search_stations = search_stations
        self._on_saved = on_saved
        self._syncing = False

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)

        hdr = Gtk.Label(label=title)
        hdr.add_css_class("erm-title")
        hdr.set_xalign(0.0)
        box.append(hdr)

        # Station (prefilled or picked: favorites + recent + catalog search)
        box.append(self._caption(_("Station")))
        self._station_lbl = Gtk.Label(label="")
        self._station_lbl.add_css_class("erm-station-name")
        self._station_lbl.set_xalign(0.0)
        self._station_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(self._station_lbl)
        self._search = Gtk.SearchEntry()
        self._search.add_css_class("erm-search")
        self._search.set_placeholder_text(_("Search favorites, recent and all stations…"))
        guard_text_field(self._search, max_length=120)
        self._search.connect("search-changed", lambda _e: self._refresh_picker())
        box.append(self._search)
        self._picker = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(self._picker)

        # Repeat
        rep_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        rep_row.append(self._caption(_("Repeat"), expand=True))
        self._kind_dd = Gtk.DropDown.new_from_strings([_(KIND_LABELS[k]) for k in KINDS])
        self._kind_dd.set_selected(KINDS.index(self._draft.kind))
        self._kind_dd.connect("notify::selected", self._on_kind)
        rep_row.append(self._kind_dd)
        box.append(rep_row)

        self._days_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._day_btns: dict[int, Gtk.ToggleButton] = {}
        for day in range(1, 8):
            tb = Gtk.ToggleButton(label=weekday_name(day))
            tb.add_css_class("erm-chip")
            tb.set_focus_on_click(False)
            tb.set_active(day in self._draft.days)
            tb.connect("toggled", self._on_day, day)
            self._day_btns[day] = tb
            self._days_row.append(tb)
        box.append(self._days_row)

        # Date (once) and time
        when_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._date_caption = self._caption(_("Date"))
        when_row.append(self._date_caption)
        self._date_btn = Gtk.MenuButton()
        self._date_btn.add_css_class("erm-btn")
        self._date_lbl = Gtk.Label(label="")
        self._date_lbl.add_css_class("erm-station-name")
        self._date_btn.set_child(self._date_lbl)
        cal_pop = Gtk.Popover()
        self._calendar = Gtk.Calendar()
        self._calendar.connect("day-selected", self._on_day_selected)
        cal_pop.set_child(self._calendar)
        self._date_btn.set_popover(cal_pop)
        when_row.append(self._date_btn)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        when_row.append(spacer)
        when_row.append(self._caption(_("Time")))
        self._hour = self._spin(0, 23, self._draft.hour)
        self._minute = self._spin(0, 59, self._draft.minute)
        when_row.append(self._hour)
        colon = Gtk.Label(label=":")
        when_row.append(colon)
        when_row.append(self._minute)
        box.append(when_row)

        # Stop after
        stop_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        stop_row.append(self._caption(_("Stop after"), expand=True))
        stop_labels = [_("Don't stop")] + [_("{0} min").format(m) for m in STOP_CHOICES[1:]] + [_("Custom…")]
        self._stop_dd = Gtk.DropDown.new_from_strings(stop_labels)
        self._custom_stop = self._spin(1, MAX_DURATION_MIN, max(1, self._draft.duration_min or 60), pad=False,
                                       on_change=self._on_stop)
        if self._draft.duration_min in STOP_CHOICES:
            self._stop_dd.set_selected(STOP_CHOICES.index(self._draft.duration_min))
        else:
            self._stop_dd.set_selected(len(STOP_CHOICES))
        self._stop_dd.connect("notify::selected", lambda *_a: self._on_stop())
        stop_row.append(self._stop_dd)
        stop_row.append(self._custom_stop)
        supports_stop = (not self._draft.streaming_uri) or (self._draft.streaming_provider == "spotify")
        self._stop_dd.set_sensitive(supports_stop)
        self._custom_stop.set_sensitive(supports_stop)
        if not supports_stop:
            self._draft.duration_min = 0
            self._stop_dd.set_selected(0)
            self._custom_stop.set_visible(False)
        box.append(stop_row)

        # Optional label
        self._label = Gtk.Entry()
        self._label.add_css_class("erm-search")
        self._label.set_placeholder_text(_("Label (optional, e.g. the show)"))
        self._label.set_text(self._draft.label)
        guard_text_field(self._label, max_length=MAX_LABEL)
        self._label.connect("changed", lambda e: setattr(self._draft, "label", e.get_text()))
        box.append(self._label)

        # Live line + conflict warning
        self._summary = Gtk.Label(label="")
        self._summary.add_css_class("erm-station-name")
        self._summary.set_xalign(0.0)
        self._summary.set_wrap(True)
        box.append(self._summary)
        self._conflict = Gtk.Label(label="")
        self._conflict.add_css_class("erm-err-text")
        self._conflict.set_xalign(0.0)
        self._conflict.set_wrap(True)
        box.append(self._conflict)
        self._error = Gtk.Label(label="")
        self._error.add_css_class("erm-err-text")
        self._error.set_xalign(0.0)
        self._error.set_wrap(True)
        self._error.set_visible(False)
        box.append(self._error)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.add_css_class("erm-btn")
        cancel_btn.connect("clicked", lambda _b: self.close())
        self._save_btn = Gtk.Button(label=_("Save"))
        self._save_btn.add_css_class("erm-btn")
        self._save_btn.add_css_class("accent")
        self._save_btn.connect("clicked", lambda _b: self._save())
        btn_row.append(cancel_btn)
        btn_row.append(self._save_btn)
        note_lbl = Gtk.Label(
            label=_("Plays audio automatically. Does not record or wake a sleeping PC.")
        )
        note_lbl.add_css_class("erm-station-meta")
        note_lbl.set_xalign(0.0)
        note_lbl.set_wrap(True)
        box.append(note_lbl)
        box.append(btn_row)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

        self.set_child(box)
        self._set_calendar(self._draft.date)
        self._on_stop()
        self._sync()
        self._tick_id = GLib.timeout_add_seconds(20, self._on_tick)
        self.connect("close-request", self._on_close)

    # -- widgets

    @staticmethod
    def _caption(text: str, *, expand: bool = False) -> Gtk.Label:
        lbl = Gtk.Label(label=text)
        lbl.add_css_class("erm-station-meta")
        lbl.set_xalign(0.0)
        lbl.set_hexpand(expand)
        return lbl

    def _spin(self, lo: int, hi: int, value: int, *, pad: bool = True,
              on_change: Callable[[], None] | None = None) -> Gtk.SpinButton:
        spin = Gtk.SpinButton.new_with_range(lo, hi, 1)
        guard_text_field(spin, max_length=4)    # bounded paste, no drop target (like every other field)
        spin.set_value(value)
        spin.set_numeric(True)
        spin.set_width_chars(3 if not pad else 2)
        if pad:
            spin.set_wrap(True)
            spin.connect("output", self._pad_output)
        spin.connect("value-changed", lambda *_a: (on_change or self._on_time)())
        return spin

    @staticmethod
    def _pad_output(spin: Gtk.SpinButton) -> bool:
        spin.set_text(f"{int(spin.get_value()):02d}")
        return True

    def _set_calendar(self, date: _dt.date) -> None:
        self._syncing = True
        try:
            self._calendar.select_day(GLib.DateTime.new_local(date.year, date.month, date.day, 12, 0, 0))
        finally:
            self._syncing = False

    # -- events

    def _on_kind(self, dd: Gtk.DropDown, _p) -> None:
        idx = dd.get_selected()
        if 0 <= idx < len(KINDS):
            self._draft.kind = KINDS[idx]
        self._sync()

    def _on_day(self, tb: Gtk.ToggleButton, day: int) -> None:
        if tb.get_active():
            self._draft.days.add(day)
        else:
            self._draft.days.discard(day)
        self._sync()

    def _on_day_selected(self, cal: Gtk.Calendar) -> None:
        if self._syncing:
            return
        d = cal.get_date()
        self._draft.date = _dt.date(d.get_year(), d.get_month(), d.get_day_of_month())
        pop = self._date_btn.get_popover()
        if pop is not None:
            pop.popdown()
        self._sync()

    def _on_time(self) -> None:
        if not hasattr(self, "_minute"):
            return
        self._draft.hour = int(self._hour.get_value())
        self._draft.minute = int(self._minute.get_value())
        if hasattr(self, "_summary"):
            self._sync()

    def _on_stop(self) -> None:
        if not hasattr(self, "_stop_dd"):
            return
        if self._draft.streaming_uri and self._draft.streaming_provider != "spotify":
            self._draft.duration_min = 0
            self._custom_stop.set_visible(False)
            if hasattr(self, "_summary"):
                self._sync()
            return
        idx = self._stop_dd.get_selected()
        custom = idx >= len(STOP_CHOICES)
        self._custom_stop.set_visible(custom)
        self._draft.duration_min = int(self._custom_stop.get_value()) if custom else STOP_CHOICES[idx]
        if hasattr(self, "_summary"):
            self._sync()

    def _pick(self, st: RadioStation) -> None:
        self._draft.station = st
        self._draft.streaming_uri = ""
        self._draft.streaming_title = ""
        self._draft.streaming_provider = ""
        if hasattr(self, "_stop_dd"):
            self._stop_dd.set_sensitive(True)
            self._custom_stop.set_sensitive(True)
        self._search.set_text("")
        self._sync()

    def _on_key(self, _c, keyval: int, _code: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def _on_tick(self) -> bool:
        self._sync()
        return True

    def _on_close(self, *_a) -> bool:
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
        return False

    # -- state

    def _refresh_picker(self) -> None:
        child = self._picker.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._picker.remove(child)
            child = nxt
        query = self._search.get_text().strip()
        if not query and self._draft.station is not None:
            return
        for st in self._search_stations(query)[:MAX_PICKER_ROWS]:
            btn = Gtk.Button()
            btn.add_css_class("erm-row")
            btn.set_focus_on_click(False)
            lbl = Gtk.Label(label="")
            lbl.set_text(" · ".join(p for p in (st.display_name, st.location_label) if p))
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            btn.set_child(lbl)
            btn.connect("clicked", lambda _b, s=st: self._pick(s))
            self._picker.append(btn)

    def _sync(self) -> None:
        d = self._draft
        st = d.station
        self._station_lbl.set_text(
            " · ".join(p for p in (st.display_name, st.location_label) if p) if st else _("No station chosen")
        )
        self._refresh_picker()
        once = d.kind == "once"
        self._days_row.set_visible(d.kind == "weekly")
        self._date_caption.set_visible(once)
        self._date_btn.set_visible(once)
        self._date_lbl.set_text(format_date(int(_dt.datetime(d.date.year, d.date.month, d.date.day, 12,
                                                                 tzinfo=d.tz).timestamp()), d.tz))
        epoch, err = d.validate()
        self._summary.set_text(d.summary())
        if err:
            self._summary.add_css_class("erm-err-text")
        else:
            self._summary.remove_css_class("erm-err-text")
        clashes = d.conflicts()
        if clashes:
            names = ", ".join(e.station.display_name for e in clashes[:3])
            self._conflict.set_text(
                _("Another start is set for the same minute: {0}. The one created first plays.").format(names)
            )
            self._conflict.set_visible(True)
        else:
            self._conflict.set_visible(False)
        self._save_btn.set_sensitive(not err)

    def _save(self) -> None:
        try:
            entry = self._draft.save()
        except (ScheduleError, TimeoutError, OSError) as exc:
            code = getattr(exc, "code", "")
            self._error.set_text(
                _("You can keep at most 100 scheduled starts.") if code == "full"
                else (str(exc) if isinstance(exc, ScheduleError) and code in ("time",)
                      else _("Could not save the schedule. Please try again."))
            )
            self._error.set_visible(True)
            self._sync()
            return
        created = self._draft.entry is None
        self.close()
        self._on_saved(entry, created)
