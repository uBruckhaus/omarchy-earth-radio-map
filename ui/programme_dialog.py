"""Programme dialog for one station.

Phase 1: no guide providers yet, so it always shows the "no guide" state with "Schedule a start…" and
"Open website". The programme guide (providers, day switcher, Now card, "Start at this time" toggles)
plugs in here: ``ProgrammeDialog`` keeps its constructor and callbacks."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk, Pango

from radio.i18n import _
from radio.station import RadioStation, is_safe_stream_url


class ProgrammeDialog(Gtk.Window):
    def __init__(
        self,
        *,
        parent: Gtk.Window | None,
        station: RadioStation,
        on_schedule_start: Callable[[RadioStation], None],
        on_open_website: Callable[[RadioStation], None] | None = None,
        on_open_schedule: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title=_("Programme"))
        self.add_css_class("erm-window")
        self.set_default_size(440, -1)
        self.set_resizable(False)
        self._station = station

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)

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

        msg = Gtk.Label(label=_("No programme guide found for this station."))
        msg.add_css_class("erm-station-name")
        msg.set_xalign(0.0)
        msg.set_wrap(True)
        msg.set_margin_top(8)
        box.append(msg)
        hint = Gtk.Label(label=_("You can still start it at a time you choose."))
        hint.add_css_class("erm-station-meta")
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        box.append(hint)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_top(6)
        sched_btn = Gtk.Button(label=_("Schedule a start…"))
        sched_btn.add_css_class("erm-btn")
        sched_btn.add_css_class("accent")
        sched_btn.connect("clicked", lambda _b: (self.close(), on_schedule_start(station)))
        row.append(sched_btn)
        if on_open_website is not None and is_safe_stream_url(station.homepage):
            web_btn = Gtk.Button(label=_("Open website"))
            web_btn.add_css_class("erm-btn")
            web_btn.connect("clicked", lambda _b: on_open_website(station))
            row.append(web_btn)
        box.append(row)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_margin_top(8)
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
        self.set_child(box)

    @property
    def station(self) -> RadioStation:
        return self._station

    def _on_key(self, _c, keyval: int, _code: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False
