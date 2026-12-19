"""Native MPRIS2 / D-Bus media player integration via Gio.DBus (zero extra dependencies)."""

from __future__ import annotations

import math

from typing import Callable

from .mpv_player import PlaybackSnapshot

BUS_NAME = "org.mpris.MediaPlayer2.EarthRadioMap"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
IFACE_ROOT = "org.mpris.MediaPlayer2"
IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
IFACE_PROPS = "org.freedesktop.DBus.Properties"

_INTROSPECTION_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg name="Offset" type="x" direction="in"/>
    </method>
    <method name="SetPosition">
      <arg name="TrackId" type="o" direction="in"/>
      <arg name="Position" type="x" direction="in"/>
    </method>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


def playback_status_to_mpris(status: str) -> str:
    if status in ("playing", "connecting", "buffering"):
        return "Playing"
    if status == "paused":
        return "Paused"
    return "Stopped"


MAX_USEC = 7 * 86400 * 1_000_000  # one week, far inside int64


def _usec(seconds) -> int:
    """Seconds as MPRIS microseconds, clamped to [0, one week]; 0 for anything not finite."""
    try:
        value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(value):
        return 0
    return int(round(max(0.0, min(value, MAX_USEC / 1_000_000)) * 1_000_000))


class MprisService:
    """Exposes Earth Radio Map over org.mpris.MediaPlayer2.EarthRadioMap for media keys & playerctl."""

    def __init__(
        self,
        *,
        on_play: Callable[[], None],
        on_pause: Callable[[], None],
        on_play_pause: Callable[[], None],
        on_stop: Callable[[], None],
        on_next: Callable[[], None],
        on_previous: Callable[[], None],
        on_volume: Callable[[int], None],
        on_raise: Callable[[], None],
        on_quit: Callable[[], None],
        on_seek: Callable[[float], None] | None = None,
        on_seek_relative: Callable[[float], None] | None = None,
    ) -> None:
        self._on_play = on_play
        self._on_pause = on_pause
        self._on_play_pause = on_play_pause
        self._on_stop = on_stop
        self._on_next = on_next
        self._on_previous = on_previous
        self._on_volume = on_volume
        self._on_raise = on_raise
        self._on_quit = on_quit
        self._on_seek = on_seek
        self._on_seek_relative = on_seek_relative

        self._snapshot = PlaybackSnapshot()
        self._can_prev_episode: bool = False
        self._can_next_episode: bool = False
        self._emitted_can_prev: bool = True
        self._emitted_can_next: bool = True
        self._conn = None
        self._owner_id = 0
        self._reg_ids: list[int] = []
        self._glib = None
        self._gio = None

        self._start()

    def _start(self) -> None:
        try:
            from gi.repository import Gio, GLib

            self._gio = Gio
            self._glib = GLib
            node_info = Gio.DBusNodeInfo.new_for_xml(_INTROSPECTION_XML)
            conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._conn = conn
            for iface in node_info.interfaces:
                reg_id = conn.register_object(
                    OBJECT_PATH,
                    iface,
                    self._on_method_call,
                    self._on_get_property,
                    self._on_set_property,
                )
                if reg_id:
                    self._reg_ids.append(reg_id)
            self._owner_id = Gio.bus_own_name_on_connection(
                conn,
                BUS_NAME,
                Gio.BusNameOwnerFlags.NONE,
                None,
                None,
            )
        except Exception:
            # Headless / no session D-Bus environment: gracefully no-op.
            self._conn = None

    def _build_metadata(self):
        GLib = self._glib
        snap = self._snapshot
        st = snap.station
        contrib = snap.contribution
        meta: dict[str, object] = {}
        if contrib is not None:
            safe_id = "".join(ch if (ch.isascii() and ch.isalnum()) else "_" for ch in contrib.id)[:64] or "topic"
            meta["mpris:trackid"] = GLib.Variant("o", f"/org/omarchy/earthradiomap/topic/{safe_id}")
            meta["xesam:title"] = GLib.Variant("s", contrib.title)
            meta["xesam:artist"] = GLib.Variant("as", [contrib.broadcaster])
            if contrib.show_title:
                meta["xesam:album"] = GLib.Variant("s", contrib.show_title)
            dur = snap.duration_sec if snap.duration_sec > 0 else float(contrib.duration_sec)
            if dur > 0:
                meta["mpris:length"] = GLib.Variant("x", _usec(dur))
            if contrib.cover_url:
                meta["mpris:artUrl"] = GLib.Variant("s", contrib.cover_url)
        elif st is not None:
            safe_id = "".join(ch if (ch.isascii() and ch.isalnum()) else "_" for ch in st.uuid)[:64] or "station"
            meta["mpris:trackid"] = GLib.Variant("o", f"/org/omarchy/earthradiomap/station/{safe_id}")
            if snap.stream_title:
                meta["xesam:title"] = GLib.Variant("s", snap.stream_title)
                meta["xesam:artist"] = GLib.Variant("as", [st.display_name])
                if st.location_label:
                    meta["xesam:album"] = GLib.Variant("s", st.location_label)
            else:
                meta["xesam:title"] = GLib.Variant("s", st.display_name)
                if st.location_label:
                    meta["xesam:artist"] = GLib.Variant("as", [st.location_label])
        else:
            meta["mpris:trackid"] = GLib.Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")
        return GLib.Variant("a{sv}", meta)

    def _effective_can_prev(self, snap: PlaybackSnapshot | None = None) -> bool:
        s = self._snapshot if snap is None else snap
        return self._can_prev_episode if s.is_on_demand else True

    def _effective_can_next(self, snap: PlaybackSnapshot | None = None) -> bool:
        s = self._snapshot if snap is None else snap
        return self._can_next_episode if s.is_on_demand else True

    def set_queue_nav(self, *, can_prev: bool, can_next: bool) -> None:
        self._can_prev_episode = bool(can_prev)
        self._can_next_episode = bool(can_next)
        if self._conn is None or self._glib is None:
            return
        GLib = self._glib
        changed: dict[str, object] = {}
        eff_prev = self._effective_can_prev()
        eff_next = self._effective_can_next()
        if eff_prev != self._emitted_can_prev:
            self._emitted_can_prev = eff_prev
            changed["CanGoPrevious"] = GLib.Variant("b", eff_prev)
        if eff_next != self._emitted_can_next:
            self._emitted_can_next = eff_next
            changed["CanGoNext"] = GLib.Variant("b", eff_next)
        if changed:
            try:
                self._conn.emit_signal(
                    None,
                    OBJECT_PATH,
                    IFACE_PROPS,
                    "PropertiesChanged",
                    GLib.Variant("(sa{sv}as)", (IFACE_PLAYER, changed, [])),
                )
            except Exception:
                pass

    def update(self, snap: PlaybackSnapshot) -> None:
        prev = self._snapshot
        self._snapshot = snap
        if self._conn is None or self._glib is None:
            return
        GLib = self._glib
        changed: dict[str, object] = {}
        if playback_status_to_mpris(prev.status) != playback_status_to_mpris(snap.status):
            changed["PlaybackStatus"] = GLib.Variant("s", playback_status_to_mpris(snap.status))
        if prev.is_on_demand != snap.is_on_demand:
            changed["CanSeek"] = GLib.Variant(
                "b", bool(snap.is_on_demand and (self._on_seek is not None or self._on_seek_relative is not None))
            )
        eff_prev = self._effective_can_prev(snap)
        eff_next = self._effective_can_next(snap)
        if eff_prev != self._emitted_can_prev:
            self._emitted_can_prev = eff_prev
            changed["CanGoPrevious"] = GLib.Variant("b", eff_prev)
        if eff_next != self._emitted_can_next:
            self._emitted_can_next = eff_next
            changed["CanGoNext"] = GLib.Variant("b", eff_next)
        prev_st = prev.station
        cur_st = snap.station
        prev_c = prev.contribution
        cur_c = snap.contribution
        if (
            (prev_st.uuid if prev_st else None) != (cur_st.uuid if cur_st else None)
            or (prev_st.display_name if prev_st else None) != (cur_st.display_name if cur_st else None)
            or (prev_c.id if prev_c else None) != (cur_c.id if cur_c else None)
            or prev.stream_title != snap.stream_title
            or (cur_c is not None and abs(prev.duration_sec - snap.duration_sec) >= 1.0)
        ):
            try:
                changed["Metadata"] = self._build_metadata()
            except Exception:  # noqa: BLE001 - never break the UI update
                pass
        prev_vol = 0.0 if prev.muted else prev.volume / 100.0
        cur_vol = 0.0 if snap.muted else snap.volume / 100.0
        if abs(prev_vol - cur_vol) >= 0.005:
            changed["Volume"] = GLib.Variant("d", cur_vol)
        if not changed:
            return
        try:
            self._conn.emit_signal(
                None,
                OBJECT_PATH,
                IFACE_PROPS,
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (IFACE_PLAYER, changed, [])),
            )
        except Exception:
            pass

    def _on_method_call(self, _conn, _sender, _obj_path, iface_name, method_name, _params, invocation) -> None:
        try:
            if iface_name == IFACE_ROOT:
                if method_name == "Raise":
                    self._on_raise()
                elif method_name == "Quit":
                    self._on_quit()
            elif iface_name == IFACE_PLAYER:
                if method_name == "Play":
                    self._on_play()
                elif method_name == "Pause":
                    self._on_pause()
                elif method_name == "PlayPause":
                    self._on_play_pause()
                elif method_name == "Stop":
                    self._on_stop()
                elif method_name == "Next":
                    self._on_next()
                elif method_name == "Previous":
                    self._on_previous()
                elif method_name == "Seek" and self._on_seek_relative is not None and _params is not None:
                    offset_us = _params.unpack()[0]
                    if isinstance(offset_us, (int, float)):
                        self._on_seek_relative(float(offset_us) / 1_000_000.0)
                elif method_name == "SetPosition" and self._on_seek is not None and _params is not None:
                    _tid, pos_us = _params.unpack()
                    if isinstance(pos_us, (int, float)) and pos_us >= 0:
                        self._on_seek(float(pos_us) / 1_000_000.0)
        except Exception:
            pass
        invocation.return_value(None)

    def _on_get_property(self, _conn, _sender, _obj_path, iface_name, prop_name):
        try:
            return self._get_property(iface_name, prop_name)
        except Exception:  # noqa: BLE001 - a bus peer's Get must never raise into GLib
            return None

    def _get_property(self, iface_name, prop_name):
        GLib = self._glib
        if iface_name == IFACE_ROOT:
            if prop_name in ("CanQuit", "CanRaise"):
                return GLib.Variant("b", True)
            if prop_name == "HasTrackList":
                return GLib.Variant("b", False)
            if prop_name == "Identity":
                return GLib.Variant("s", "Earth Radio Map")
            if prop_name == "DesktopEntry":
                return GLib.Variant("s", "org.omarchy.earthradiomap")
            if prop_name == "SupportedUriSchemes":
                return GLib.Variant("as", ["http", "https"])
            if prop_name == "SupportedMimeTypes":
                return GLib.Variant("as", ["audio/mpeg", "audio/aac", "audio/ogg"])
        elif iface_name == IFACE_PLAYER:
            if prop_name == "PlaybackStatus":
                return GLib.Variant("s", playback_status_to_mpris(self._snapshot.status))
            if prop_name == "Metadata":
                return self._build_metadata()
            if prop_name == "Volume":
                vol = 0.0 if self._snapshot.muted else self._snapshot.volume / 100.0
                return GLib.Variant("d", vol)
            if prop_name == "Position":
                pos_us = _usec(self._snapshot.position_sec) if self._snapshot.is_on_demand else 0
                return GLib.Variant("x", pos_us)
            if prop_name == "CanGoNext":
                return GLib.Variant("b", self._effective_can_next())
            if prop_name == "CanGoPrevious":
                return GLib.Variant("b", self._effective_can_prev())
            if prop_name in ("CanPlay", "CanPause", "CanControl"):
                return GLib.Variant("b", True)
            if prop_name == "CanSeek":
                return GLib.Variant(
                    "b",
                    bool(
                        self._snapshot.is_on_demand
                        and (self._on_seek is not None or self._on_seek_relative is not None)
                    ),
                )
        return None

    def _on_set_property(self, _conn, _sender, _obj_path, iface_name, prop_name, value) -> bool:
        if iface_name == IFACE_PLAYER and prop_name == "Volume":
            try:
                v = float(value.unpack())
                self._on_volume(max(0, min(100, int(round(v * 100.0)))))
                return True
            except Exception:
                return False
        return False

    def dispose(self) -> None:
        if self._conn is not None:
            if self._owner_id and self._gio is not None:
                try:
                    self._gio.bus_unown_name(self._owner_id)
                except Exception:
                    pass
                self._owner_id = 0
            for reg_id in self._reg_ids:
                try:
                    self._conn.unregister_object(reg_id)
                except Exception:
                    pass
            self._reg_ids.clear()
            self._conn = None
