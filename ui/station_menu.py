"""One station menu for every list (Favorites, Recent, station drawer): the "…" button and right-click.

Order (shared with Maprisma Radio): Play · Programme… · Schedule start… — Show on map · Open website ·
Copy stream URL · Add to favorites — and, when the station is a favorite: Move up / Move down ·
Rename… · Set group… · Remove from favorites (last, destructive, with Undo)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from radio.i18n import _
from radio.station import RadioStation, is_safe_stream_url

from .input_guard import guard_text_field

StationCb = Callable[[RadioStation], None]


@dataclass
class StationMenuActions:
    play: StationCb
    focus: StationCb
    show_programme: StationCb | None = None
    schedule_start: StationCb | None = None
    open_website: StationCb | None = None
    copy_stream_url: StationCb | None = None
    toggle_favorite: StationCb | None = None
    is_favorite: Callable[[str], bool] = lambda _uuid: False
    favorite_position: Callable[[str], tuple[int, int] | None] = lambda _uuid: None
    move_favorite: Callable[[int, int], None] | None = None
    rename_favorite: Callable[[str, str], None] | None = None
    set_favorite_group: Callable[[str, str], None] | None = None
    remove_favorite: Callable[[str], None] | None = None


@dataclass(frozen=True)
class MenuItem:
    """One menu line: ``kind`` is action, separator or inline (an entry revealed by its button)."""

    key: str
    label: str = ""
    kind: str = "action"
    enabled: bool = True
    destructive: bool = False


def menu_items(st: RadioStation, actions: StationMenuActions) -> list[MenuItem]:
    """The menu for ``st`` as data (also what the tests check)."""
    items: list[MenuItem] = [MenuItem("play", _("Play"))]
    if actions.show_programme is not None:
        items.append(MenuItem("programme", _("Programme…")))
    if actions.schedule_start is not None:
        items.append(MenuItem("schedule", _("Schedule start…")))
    items.append(MenuItem("sep1", kind="separator"))
    items.append(MenuItem("focus", _("Show on map"), enabled=st.has_geo))
    if actions.open_website is not None and is_safe_stream_url(st.homepage):
        items.append(MenuItem("website", _("Open website")))
    if actions.copy_stream_url is not None and is_safe_stream_url(st.stream_url):
        items.append(MenuItem("copy", _("Copy stream URL")))
    is_fav = actions.is_favorite(st.uuid)
    if not is_fav:
        if actions.toggle_favorite is not None:
            items.append(MenuItem("favorite", _("Add to favorites")))
        return items
    items.append(MenuItem("sep2", kind="separator"))
    pos = actions.favorite_position(st.uuid)
    if pos is not None and actions.move_favorite is not None:
        idx, count = pos
        items.append(MenuItem("move_up", _("Move up"), enabled=idx > 0))
        items.append(MenuItem("move_down", _("Move down"), enabled=idx + 1 < count))
    if actions.rename_favorite is not None:
        items.append(MenuItem("rename", _("Rename…"), kind="inline"))
    if actions.set_favorite_group is not None:
        items.append(MenuItem("group", _("Set group…"), kind="inline"))
    if actions.remove_favorite is not None or actions.toggle_favorite is not None:
        items.append(MenuItem("unfavorite", _("Remove from favorites"), destructive=True))
    return items


def build_station_popover(st: RadioStation, actions: StationMenuActions) -> Gtk.Popover:
    pop = Gtk.Popover()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    box.set_margin_top(6)
    box.set_margin_bottom(6)
    box.set_margin_start(6)
    box.set_margin_end(6)
    box.set_size_request(190, -1)

    def run(cb: Callable[[], None]) -> None:
        pop.popdown()
        GLib.idle_add(lambda: (cb(), False)[1])

    def handlers() -> dict[str, Callable[[], None]]:
        out: dict[str, Callable[[], None]] = {"play": lambda: actions.play(st), "focus": lambda: actions.focus(st)}
        if actions.show_programme is not None:
            out["programme"] = lambda: actions.show_programme(st)
        if actions.schedule_start is not None:
            out["schedule"] = lambda: actions.schedule_start(st)
        if actions.open_website is not None:
            out["website"] = lambda: actions.open_website(st)
        if actions.copy_stream_url is not None:
            out["copy"] = lambda: actions.copy_stream_url(st)
        if actions.toggle_favorite is not None:
            out["favorite"] = lambda: actions.toggle_favorite(st)
        pos = actions.favorite_position(st.uuid)
        if pos is not None and actions.move_favorite is not None:
            idx = pos[0]
            out["move_up"] = lambda: actions.move_favorite(idx, idx - 1)
            out["move_down"] = lambda: actions.move_favorite(idx, idx + 1)
        if actions.remove_favorite is not None:
            out["unfavorite"] = lambda: actions.remove_favorite(st.uuid)
        elif actions.toggle_favorite is not None:
            out["unfavorite"] = lambda: actions.toggle_favorite(st)
        return out

    cbs = handlers()
    for item in menu_items(st, actions):
        if item.kind == "separator":
            sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            sep.add_css_class("erm-menu-sep")
            box.append(sep)
            continue
        if item.kind == "inline":
            if item.key == "rename":
                _append_inline(box, pop, item.label, _("Nickname…"), st.custom_name, 120, _("Save"),
                               lambda text: actions.rename_favorite(st.uuid, text))
            else:
                _append_inline(box, pop, item.label, _("Group (e.g. Focus)…"), st.group, 48, _("Set"),
                               lambda text: actions.set_favorite_group(st.uuid, text))
            continue
        btn = Gtk.Button(label=item.label)
        btn.add_css_class("erm-btn")
        if item.destructive:
            btn.add_css_class("destructive")
        btn.set_focus_on_click(False)
        btn.set_sensitive(item.enabled and item.key in cbs)
        cb = cbs.get(item.key)
        if cb is not None:
            btn.connect("clicked", lambda _b, fn=cb: run(fn))
        box.append(btn)
    pop.set_child(box)
    return pop


def _append_inline(box: Gtk.Box, pop: Gtk.Popover, label: str, placeholder: str, initial: str,
                   max_len: int, submit_label: str, on_submit: Callable[[str], None]) -> None:
    toggle = Gtk.Button(label=label)
    toggle.add_css_class("erm-btn")
    toggle.set_focus_on_click(False)
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    row.set_visible(False)
    entry = Gtk.Entry()
    entry.add_css_class("erm-search")
    entry.set_placeholder_text(placeholder)
    entry.set_text(initial)
    entry.set_width_chars(14)
    entry.set_hexpand(True)
    guard_text_field(entry, max_length=max_len)
    save = Gtk.Button(label=submit_label)
    save.add_css_class("erm-btn")
    save.set_focus_on_click(False)

    def submit(*_args) -> None:
        text = entry.get_text()
        pop.popdown()
        GLib.idle_add(lambda: (on_submit(text), False)[1])

    def reveal(_b) -> None:
        row.set_visible(not row.get_visible())
        if row.get_visible():
            entry.grab_focus()

    toggle.connect("clicked", reveal)
    entry.connect("activate", submit)
    save.connect("clicked", submit)
    row.append(entry)
    row.append(save)
    box.append(toggle)
    box.append(row)


def attach_station_menu(row: Gtk.Widget, st: RadioStation, actions: StationMenuActions,
                        tooltip: str) -> Gtk.MenuButton:
    """Adds the always-visible "…" button to ``row`` and opens the same menu on right-click.
    The popover is built when it opens, so it always shows the current favorite state."""
    menu_btn = Gtk.MenuButton()
    menu_btn.set_icon_name("view-more-symbolic")
    menu_btn.add_css_class("erm-icon-btn")
    menu_btn.set_focus_on_click(False)
    menu_btn.set_valign(Gtk.Align.CENTER)
    menu_btn.set_tooltip_text(tooltip)
    menu_btn.set_create_popup_func(lambda btn, *_a: btn.set_popover(build_station_popover(st, actions)))

    right = Gtk.GestureClick()
    right.set_button(3)

    def on_right(gesture: Gtk.GestureClick, _n: int, _x: float, _y: float) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        menu_btn.popup()

    right.connect("pressed", on_right)
    row.add_controller(right)
    if isinstance(row, Gtk.Box):
        row.append(menu_btn)
    return menu_btn
