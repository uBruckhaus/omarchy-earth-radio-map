"""Small layout helpers for narrow windows.

A tiling compositor can give the window less width than its content asks for; GTK then clips the
right side. These widgets keep the minimum width of the window content small:

- WidthWatcher reports the width it gets (the real window width, even when the content overflows),
  so the app can switch to compact layouts by width, never by what the content asks for.
- TagStrip shows as many tag badges as fit next to each other and hides the rest, so a row of
  tags never sets the minimum width of a list row.
"""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk


class WidthWatcher(Gtk.Widget):
    """Bin that passes its size straight to its child and reports width changes (idle, once)."""

    def __init__(self, child: Gtk.Widget, on_width: Callable[[int], None]) -> None:
        super().__init__()
        self._child = child
        self._on_width = on_width
        self._width = -1
        self._pending = 0
        child.set_parent(self)

    def do_get_request_mode(self):
        if self._child is None:
            return Gtk.SizeRequestMode.CONSTANT_SIZE
        return self._child.get_request_mode()  # keep height-for-width of wrapping labels

    def do_measure(self, orientation, for_size):
        if self._child is None:
            return 0, 0, -1, -1
        return self._child.measure(orientation, for_size)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        if self._child is None:
            return
        self._child.allocate(width, height, baseline, None)
        if width != self._width:
            self._width = width
            if self._pending == 0:
                # never change the layout from inside an allocation
                self._pending = GLib.idle_add(self._emit)

    def _emit(self) -> bool:
        self._pending = 0
        self._on_width(self._width)
        return GLib.SOURCE_REMOVE

    @property
    def width(self) -> int:
        return self._width

    def do_dispose(self) -> None:
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0
        if self._child is not None:
            self._child.unparent()
            self._child = None
        Gtk.Widget.do_dispose(self)


class TagStrip(Gtk.Widget):
    """Horizontal row of badges: minimum width 0, shows the leading badges that fit completely."""

    def __init__(self, spacing: int = 4) -> None:
        super().__init__()
        self._spacing = spacing
        self._children: list[Gtk.Widget] = []
        self.set_overflow(Gtk.Overflow.HIDDEN)

    def append(self, child: Gtk.Widget) -> None:
        self._children.append(child)
        child.set_parent(self)

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            nat = 0
            for i, c in enumerate(self._children):
                nat += c.measure(orientation, -1)[1] + (self._spacing if i else 0)
            return 0, nat, -1, -1
        mn = nat = 0
        for c in self._children:
            cmin, cnat, _b1, _b2 = c.measure(orientation, -1)
            mn, nat = max(mn, cmin), max(nat, cnat)
        return mn, nat, -1, -1

    def do_size_allocate(self, width: int, height: int, _baseline: int) -> None:
        x = 0
        full = True
        for c in self._children:
            w = c.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
            fits = full and x + w <= width
            full = fits
            c.set_child_visible(fits)
            if fits:
                pos = Graphene.Point()
                pos.x, pos.y = float(x), 0.0
                c.allocate(w, height, -1, Gsk.Transform.new().translate(pos))
                x += w + self._spacing

    def do_dispose(self) -> None:
        for c in self._children:
            c.unparent()
        self._children = []
        Gtk.Widget.do_dispose(self)


def make_scroll_strip(scrolled: Gtk.ScrolledWindow) -> Gtk.ScrolledWindow:
    """A one-row strip (view tabs, genre chips) that scrolls sideways when the window is narrow.

    The mouse wheel scrolls it horizontally (only while it overflows; otherwise the event goes on),
    and the "erm-strip" class fades the edge that has more buttons behind it."""
    scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
    scrolled.add_css_class("erm-strip")
    wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
    wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    def on_scroll(_ctrl, _dx: float, dy: float) -> bool:
        adj = scrolled.get_hadjustment()
        room = adj.get_upper() - adj.get_page_size()
        if dy == 0 or room <= 0:
            return False
        step = 48.0 if wheel.get_unit() == Gdk.ScrollUnit.WHEEL else 1.0
        adj.set_value(max(0.0, min(room, adj.get_value() + dy * step)))
        return True

    wheel.connect("scroll", on_scroll)
    scrolled.add_controller(wheel)
    return scrolled
