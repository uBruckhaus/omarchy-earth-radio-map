"""Bounded clipboard paste & drop guard for GTK 4 text inputs (Omarchy finding 7d)."""

from __future__ import annotations

import shutil
import subprocess

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GObject, Gtk

MAX_PASTE_BYTES = 4096
PASTE_TIMEOUT_SECS = 2.0


def read_bounded_clipboard(max_bytes: int = MAX_PASTE_BYTES) -> str:
    """Read plain text from Wayland clipboard via wl-paste with strict byte & time caps."""
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return ""
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            [wl_paste, "--no-newline", "--type", "text/plain;charset=utf-8"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        data = proc.stdout.read(max_bytes + 1)
        try:
            proc.wait(timeout=PASTE_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=0.5)
            return ""
        text = data[:max_bytes].decode("utf-8", "replace")
        # Single-line clean text without control chars
        return "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F else " " for ch in text).strip()
    except OSError:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return ""


def _strip_drop_targets(widget: Gtk.Widget) -> None:
    controllers = widget.observe_controllers()
    to_remove: list[Gtk.EventController] = []
    for idx in range(controllers.get_n_items()):
        ctrl = controllers.get_item(idx)
        if isinstance(ctrl, Gtk.DropTarget):
            to_remove.append(ctrl)
    for ctrl in to_remove:
        widget.remove_controller(ctrl)


def guard_text_field(widget: Gtk.Widget, *, max_length: int = 160) -> None:
    """Apply max length, bounded clipboard paste, and drop-target removal to a GTK4 entry."""
    delegate = widget.get_delegate() if hasattr(widget, "get_delegate") else widget
    if delegate is None:
        delegate = widget

    if hasattr(delegate, "set_max_length"):
        delegate.set_max_length(max_length)
    elif hasattr(widget, "set_max_length"):
        widget.set_max_length(max_length)

    _strip_drop_targets(widget)
    if delegate is not widget:
        _strip_drop_targets(delegate)

    def _on_paste(editable: Gtk.Editable) -> None:
        GObject.signal_stop_emission_by_name(editable, "paste-clipboard")
        text = read_bounded_clipboard(MAX_PASTE_BYTES)
        if not text:
            return
        cur = editable.get_text() if hasattr(editable, "get_text") else ""
        sel_len = 0
        if hasattr(editable, "get_selection_bounds"):
            bounds = editable.get_selection_bounds()
            if bounds and bounds[0]:
                sel_len = max(0, int(bounds[2]) - int(bounds[1]))
        room = max(0, max_length - max(0, len(cur) - sel_len))
        if room <= 0:
            return
        snippet = text[:room]
        if hasattr(editable, "delete_selection"):
            editable.delete_selection()
        pos = editable.get_position() if hasattr(editable, "get_position") else len(cur)
        editable.insert_text(snippet, pos)
        if hasattr(editable, "set_position"):
            editable.set_position(pos + len(snippet))

    if GObject.signal_lookup("paste-clipboard", delegate.__gtype__) != 0:
        delegate.connect("paste-clipboard", _on_paste)
