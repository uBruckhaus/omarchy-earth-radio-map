"""Bounded clipboard paste & drop guard for GTK 4 text inputs (Omarchy finding 7d)."""

from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, GObject, Gtk

MAX_PASTE_BYTES = 4096
PASTE_TIMEOUT_SECS = 2.0


def read_bounded_clipboard(max_bytes: int = MAX_PASTE_BYTES, timeout: float = PASTE_TIMEOUT_SECS) -> str:
    """Plain text from the Wayland clipboard via wl-paste: at most ``max_bytes`` and ONE overall
    deadline (a clipboard owner that drips bytes or never closes the pipe is cut off). Runs on a
    worker thread (see guard_text_field), never on the GTK main loop."""
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return ""
    proc: subprocess.Popen | None = None
    sel: selectors.BaseSelector | None = None
    try:
        proc = subprocess.Popen(
            [wl_paste, "--no-newline", "--type", "text/plain;charset=utf-8"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        data = bytearray()
        while len(data) <= max_bytes:
            left = deadline - time.monotonic()
            if left <= 0:
                return ""
            # selectors (epoll), not select.select: no FD_SETSIZE limit on the pipe's fd number
            if not sel.select(left):
                return ""
            chunk = os.read(fd, min(4096, max_bytes + 1 - len(data)))
            if not chunk:
                break
            data += chunk
        text = bytes(data[:max_bytes]).decode("utf-8", "replace")
        # Single-line clean text without control chars
        return "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F else " " for ch in text).strip()
    except (OSError, ValueError):
        return ""
    finally:
        if sel is not None:
            sel.close()
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass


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

    busy = [False]

    def _insert(editable: Gtk.Editable, text: str) -> bool:
        if not text or editable.get_root() is None:
            return False
        cur = editable.get_text() if hasattr(editable, "get_text") else ""
        sel_len = 0
        if hasattr(editable, "get_selection_bounds"):
            bounds = editable.get_selection_bounds()
            if isinstance(bounds, tuple):
                if len(bounds) == 3 and bounds[0]:
                    sel_len = max(0, int(bounds[2]) - int(bounds[1]))
                elif len(bounds) == 2:
                    sel_len = max(0, int(bounds[1]) - int(bounds[0]))
        room = max(0, max_length - max(0, len(cur) - sel_len))
        if room <= 0:
            return False
        snippet = text[:room]
        if hasattr(editable, "delete_selection"):
            editable.delete_selection()
        pos = editable.get_position() if hasattr(editable, "get_position") else len(cur)
        editable.insert_text(snippet, pos)
        if hasattr(editable, "set_position"):
            editable.set_position(pos + len(snippet))
        return False

    def _on_paste(editable: Gtk.Editable) -> None:
        GObject.signal_stop_emission_by_name(editable, "paste-clipboard")

        if busy[0]:
            return                       # one clipboard read at a time (Ctrl+V held down)
        busy[0] = True

        def done(text: str) -> bool:
            busy[0] = False
            return _insert(editable, text)

        def work() -> None:
            text = ""
            try:
                text = read_bounded_clipboard(MAX_PASTE_BYTES)
            finally:
                GLib.idle_add(done, text)

        threading.Thread(target=work, name="erm-paste", daemon=True).start()

    if GObject.signal_lookup("paste-clipboard", delegate.__gtype__) != 0:
        delegate.connect("paste-clipboard", _on_paste)
