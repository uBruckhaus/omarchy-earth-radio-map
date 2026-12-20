"""Per-play local stream relay: the only address mpv ever connects to.

mpv never gets a remote URL. Each play starts one :class:`StreamRelay`, an HTTP server on
``127.0.0.1`` with a random port, and hands mpv ``http://127.0.0.1:<port>/r/<id>/<mac>/<name>``.
The relay fetches the station through :func:`radio.net.open_stream` (the app's hardened client: every
address public, connect to the checked IP, every redirect hop validated and re-pinned, at most 5 hops),
so the public-address policy applies to every connection mpv's playback causes:

- **Routes** are per URI: ``<id>`` is a counter, ``<mac>`` 160 bits of HMAC-SHA256 under a per-play
  random key, checked with :func:`hmac.compare_digest`. Anything else answers 404, methods other than
  GET/HEAD 405. Request heads are capped (8 KiB, one 3 s deadline), at most 8 connections at a time.
- **Headers:** upstream gets only ``Range``, ``Icy-MetaData: 1`` and the app's User-Agent; mpv gets only
  Content-Type (audio/video media types, Ogg, MP4 or octet-stream; never a playlist type),
  Content-Length, Content-Range, Accept-Ranges and icy-name / genre / br / metaint / description,
  stripped of control characters and capped.
- **Body:** streamed in 64 KiB pieces, read only after the previous piece was written to mpv
  (backpressure, nothing buffered beyond that); an upstream that stalls for 30 s is dropped. Bounded
  reads (sniffing, playlists, keys) have one overall deadline each, so a dripping server cannot hold a
  connection slot.
- **Manifests and playlists are never passed through raw.** A body (from offset 0, after any ID3v2
  tags) that is text or starts like a playlist/manifest, or whose Content-Type is a playlist/XML type,
  is parsed or refused: ``.pls``/``.m3u`` entries are validated and the first one that connects
  through the same client is streamed (8 attempts in all, two levels); HLS playlists are parsed
  strictly and re-written from scratch, so that EVERY URI (variants, segments, EXT-X-KEY, EXT-X-MAP,
  EXT-X-MEDIA, ...) becomes its own relay route and nothing else the server wrote reaches mpv; an
  unknown tag that carries a URI, a malformed attribute list or a non-http(s) URI refuses the stream;
  DASH (``.mpd``) and other manifests are refused. Raw routes never carry a playlist extension or
  Content-Type, so FFmpeg's HLS demuxer only ever reads the relay's own rewritten playlists.

Policy refusals are reported once through ``on_error(code)`` (``blocked`` | ``dash`` |
``unsupported`` | ``no_entry``); mpv gets a 502. Nothing here can raise into the UI.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import posixpath
import re
import secrets
import socket
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit

from . import net
from .station import is_safe_stream_url

MAX_CONNECTIONS = 8
MAX_ROUTES = 20000
MAX_REQUEST_HEAD = 8192
REQUEST_HEAD_TIMEOUT = 3.0
DOWNSTREAM_SEND_TIMEOUT = 300.0
CHUNK = 64 * 1024
SNIFF_BYTES = 512
ID3_SKIP_CAP = 2 * 1024 * 1024      # FFmpeg's probe window is 1 MiB: past this a tag hides nothing
MAX_ID3_TAGS = 8                    # stacked ID3v2 tags before the audio (real files have one)
MIN_ICY_METAINT = 1024              # SHOUTcast/Icecast use 4096-16000; tiny intervals are refused
MAX_ICY_METAINT = 1_000_000
MAX_HLS_QUOTED = 1024               # quoted HLS attribute value
MAX_HLS_LINE = 3800                 # FFmpeg's hls.c reads lines into 4096 bytes and cuts the rest
BOUNDED_READ_TIMEOUT = 15.0         # one deadline for each sniff / playlist / key read
MAX_PLAYLIST_BYTES = 1024 * 1024
MAX_KEY_BYTES = 4096
MAX_ENTRIES_TRIED = 8               # .pls/.m3u entries tried per request, all levels together
MAX_PLAYLIST_DEPTH = 2
MAX_HEADER_VALUE = 256
MAC_HEX = 40  # 160 bits

_PATH_RE = re.compile(r"/r/(\d{1,9})/([0-9a-f]{%d})/([A-Za-z0-9._-]{1,24})" % MAC_HEX)
_REQUEST_LINE_RE = re.compile(rb"([A-Z]{1,16}) (\S{1,4096}) HTTP/1\.[01]")
_RANGE_RE = re.compile(r"bytes=(\d{1,15})-(\d{0,15})")
_CONTENT_RANGE_RE = re.compile(r"bytes (\d{1,15})-(\d{1,15})/(\d{1,15}|\*)")
_CONTENT_RANGE_416_RE = re.compile(r"bytes \*/\d{1,15}")
_RAW_CONTENT_TYPE_RE = re.compile(
    r"(audio/[a-z0-9.+-]{1,64}|video/[a-z0-9.+-]{1,64}|application/(ogg|octet-stream|mp4))"
)
_PLAYLIST_TYPES = frozenset({
    "audio/x-mpegurl", "audio/mpegurl", "application/x-mpegurl", "application/vnd.apple.mpegurl",
    "audio/x-scpls", "application/pls+xml", "audio/scpls", "application/dash+xml", "video/vnd.mpeg.dash.mpd",
    "audio/x-ms-asx", "video/x-ms-asf-plugin", "application/xspf+xml", "application/smil+xml",
})
_DASH_TYPES = frozenset({"application/dash+xml", "video/vnd.mpeg.dash.mpd"})
# extensions a raw relay route may carry (FFmpeg's HLS segment check wants them); never m3u/m3u8/pls/mpd
_MEDIA_EXTS = frozenset({
    "aac", "ac3", "eac3", "ec3", "mp3", "mp2", "mp4", "m4a", "m4s", "m4v", "mov", "ts", "mpg", "mpeg",
    "mpegts", "ogg", "oga", "opus", "flac", "wav", "mkv", "webm", "cmfa", "cmfv", "fmp4", "3gp",
})
_EXT_RE = re.compile(r"[a-z0-9]{1,8}")
_MANIFEST_MARKERS = (
    b"#extm3u", b"#extinf", b"#ext-x-", b"[playlist]", b"[reference]", b"<?xml", b"<mpd", b"<asx",
    b"<smil", b"<playlist", b"<!doctype", b"<html", b"<?wpl", b"ffconcat", b"# mpv edl", b"file \"",
    b"file '", b"#extvlcopt",
)   # multi-byte markers only: a live stream may start mid-frame on any single byte
_URL_START_RE = re.compile(rb"[a-z][a-z0-9+.-]{0,15}:", re.IGNORECASE)

# HLS tags whose URI attribute is rewritten, and the route kind it gets
_HLS_URI_TAGS = {
    "#EXT-X-KEY": "key",
    "#EXT-X-SESSION-KEY": "key",
    "#EXT-X-MAP": "segment",
    "#EXT-X-MEDIA": "playlist",
    "#EXT-X-I-FRAME-STREAM-INF": "playlist",
    "#EXT-X-RENDITION-REPORT": "playlist",
    "#EXT-X-PART": "segment",
    "#EXT-X-PRELOAD-HINT": "segment",
}
# attribute-list tags without a URI
_HLS_ATTR_TAGS = frozenset({"#EXT-X-STREAM-INF", "#EXT-X-START", "#EXT-X-SERVER-CONTROL", "#EXT-X-PART-INF"})
# single-value tags: the value must match, the line is written back as tag + value
_HLS_VALUE_TAGS = {
    "#EXT-X-VERSION": re.compile(r"\d{1,3}"),
    "#EXT-X-TARGETDURATION": re.compile(r"\d{1,9}"),
    "#EXT-X-MEDIA-SEQUENCE": re.compile(r"\d{1,19}"),
    "#EXT-X-DISCONTINUITY-SEQUENCE": re.compile(r"\d{1,19}"),
    "#EXT-X-PLAYLIST-TYPE": re.compile(r"VOD|EVENT"),
    "#EXT-X-BYTERANGE": re.compile(r"\d{1,19}(@\d{1,19})?"),
    "#EXT-X-PROGRAM-DATE-TIME": re.compile(r"[0-9T:.+Z-]{1,40}"),
    "#EXT-X-BITRATE": re.compile(r"\d{1,12}"),
    "#EXT-X-ALLOW-CACHE": re.compile(r"YES|NO"),
}
_HLS_FLAG_TAGS = frozenset({
    "#EXTM3U", "#EXT-X-ENDLIST", "#EXT-X-DISCONTINUITY", "#EXT-X-I-FRAMES-ONLY",
    "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-GAP",
})
_EXTINF_RE = re.compile(r"#EXTINF:(\d{1,9}(?:\.\d{1,9})?)(?:[,\s].*)?", re.IGNORECASE)
# informational tags that may carry URIs players do not use: dropped, never forwarded
_HLS_DROPPED_TAGS = frozenset({"#EXT-X-SESSION-DATA", "#EXT-X-CONTENT-STEERING", "#EXT-X-DATERANGE"})
_ATTR_NAME_RE = re.compile(r"[A-Z0-9-]{1,64}")
_ATTR_TOKEN_RE = re.compile(r"[A-Za-z0-9._+/@:-]{1,256}")
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


class RelayRefusal(Exception):
    """The stream breaks the policy; ``code`` is blocked | dash | unsupported | no_entry."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class _Route:
    url: str
    kind: str  # entry | playlist | segment | key
    name: str


# ---------------------------------------------------------------------------------------------------
# Body classification
# ---------------------------------------------------------------------------------------------------

def looks_like_text(prefix: bytes) -> bool:
    """True when ``prefix`` is text: UTF-8 (BOM optional) or UTF-16 with a BOM, no control characters
    but tab/CR/LF/FF. Compressed audio never is (MP3/AAC frame headers, ``OggS\\x00``, ``fLaC\\x00``,
    MPEG-TS 0x47 + binary)."""
    if not prefix:
        return False
    p = bytes(prefix)
    if p[:2] in (b"\xff\xfe", b"\xfe\xff"):
        body = p[2:]
        body = body[: len(body) - len(body) % 2]
        try:
            s = body.decode("utf-16-le" if p[:2] == b"\xff\xfe" else "utf-16-be")
        except UnicodeDecodeError:
            return False
        return _printable(s)
    if p.startswith(b"\xef\xbb\xbf"):
        p = p[3:]
        if not p:
            return True
    for cut in range(0, 4):
        try:
            s = p[: len(p) - cut].decode("utf-8")
        except UnicodeDecodeError:
            continue
        return bool(s) and _printable(s)
    return False


def has_manifest_marker(prefix: bytes) -> bool:
    """True when ``prefix`` starts (after BOMs, NULs of UTF-16 and whitespace) like a playlist, a
    manifest, a markup page or a URL list, whatever its encoding or stray control bytes."""
    p = bytes(prefix[:SNIFF_BYTES])
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if p.startswith(bom):
            p = p[len(bom):]
            break
    if p[:16].count(b"\x00") >= 4:   # UTF-16 without BOM
        p = p.replace(b"\x00", b"")
    p = p.lstrip(b" \t\r\n\x0b\x0c").lower()
    if p.startswith(_MANIFEST_MARKERS):
        return True
    m = _URL_START_RE.match(p)
    return bool(m and p[m.end():m.end() + 2] == b"//")


def _printable(s: str) -> bool:
    for ch in s:
        o = ord(ch)
        if o < 0x20 and ch not in "\t\n\r\f":
            return False
        if o == 0x7F or 0x80 <= o < 0xA0 or 0xD800 <= o < 0xE000:
            return False
    return True


def decode_text(body: bytes) -> str:
    if body.startswith(b"\xef\xbb\xbf"):
        return body[3:].decode("utf-8", "replace")
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return body.decode("utf-16", "replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("latin-1")


def _url_ext(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    ext = posixpath.splitext(posixpath.basename(path))[1][1:].lower()
    return ext if _EXT_RE.fullmatch(ext) else ""


def _media_type(headers: dict[str, str]) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _is_manifest_type(ctype: str) -> bool:
    return ctype in _PLAYLIST_TYPES or "xml" in ctype or "mpegurl" in ctype or ctype.startswith("text/")


def _clean_value(value: str, cap: int = MAX_HEADER_VALUE) -> str:
    out = "".join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    return out.strip()[:cap]


def classify_text(text: str, ctype: str = "", ext: str = "") -> str:
    """hls | m3u | pls | dash | unknown for a text body (``ctype``/``ext`` of the answer as hints)."""
    lines = [ln.strip() for ln in _LINE_SPLIT_RE.split(text)]
    lines = [ln for ln in lines if ln]
    if not lines:
        return "unknown"
    first = lines[0].upper()
    if first.startswith("#EXTM3U") and any(ln.upper().startswith("#EXT-X-") for ln in lines):
        return "hls"
    low = text.lower()
    if first.startswith("[PLAYLIST]"):
        return "pls"
    if "<mpd" in low[:4096]:
        return "dash"
    if first.startswith("#EXTM3U") or first.startswith("#EXTINF"):
        return "m3u"
    if re.match(r"[a-z][a-z0-9+.-]{0,15}://", lines[0], re.IGNORECASE):
        return "m3u"
    if "scpls" in ctype or "pls+xml" in ctype or ext == "pls":
        return "pls"
    if "mpegurl" in ctype or ext in ("m3u", "m3u8"):
        return "m3u"   # plain list of (possibly relative) entries
    return "unknown"


def playlist_entries(text: str, kind: str) -> list[str]:
    """The stream URLs of a .pls / .m3u text, in order (at most 500)."""
    out: list[str] = []
    for raw in _LINE_SPLIT_RE.split(text):
        line = raw.strip()
        if not line:
            continue
        if kind == "pls":
            m = re.fullmatch(r"file\d{1,4}\s*=\s*(\S+)", line, re.IGNORECASE)
            if m:
                out.append(m.group(1))
        elif not line.startswith("#"):
            out.append(line)
        if len(out) >= 500:
            break
    return out


# ---------------------------------------------------------------------------------------------------
# HLS: strict parse, canonical rewrite
# ---------------------------------------------------------------------------------------------------

def parse_hls_attributes(text: str) -> list[tuple[str, str, bool]]:
    """``[(NAME, value, quoted)]`` of an HLS attribute list; RelayRefusal for anything malformed:
    lower-case or odd names, a missing ``=``, an unclosed quote, a stray character, a duplicate name."""
    out: list[tuple[str, str, bool]] = []
    i, n = 0, len(text)
    if n == 0:
        raise RelayRefusal("unsupported", "Empty HLS attribute list")
    while True:
        m = _ATTR_NAME_RE.match(text, i)
        if not m or m.end() >= n or text[m.end()] != "=":
            raise RelayRefusal("unsupported", "Malformed HLS attribute")
        name = m.group()
        i = m.end() + 1
        if i < n and text[i] == '"':
            j = text.find('"', i + 1)
            if j < 0:
                raise RelayRefusal("unsupported", "Unclosed quote in HLS attribute")
            value, quoted, i = text[i + 1:j], True, j + 1
            if len(value) > MAX_HLS_QUOTED:
                raise RelayRefusal("unsupported", "HLS attribute value too long")
        else:
            m2 = _ATTR_TOKEN_RE.match(text, i)
            if not m2:
                raise RelayRefusal("unsupported", "Malformed HLS attribute value")
            value, quoted, i = m2.group(), False, m2.end()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise RelayRefusal("unsupported", "Control character in HLS attribute")
        if "\\" in value:
            # FFmpeg's ff_parse_key_value() treats a backslash as an escape inside quotes: refuse rather
            # than parse a line differently from it
            raise RelayRefusal("unsupported", "Backslash in HLS attribute")
        out.append((name, value, quoted))
        if i == n:
            break
        if text[i] != "," or i + 1 == n:
            raise RelayRefusal("unsupported", "Malformed HLS attribute list")
        i += 1
    names = [a[0] for a in out]
    if len(set(names)) != len(names):
        raise RelayRefusal("unsupported", "Duplicate HLS attribute")
    return out


def rewrite_hls(text: str, base_url: str, register: Callable[[str, str, str], str]) -> str:
    """A new playlist built only from validated pieces of ``text``: every URI is replaced by
    ``register(absolute_url, kind, ext)``, single-value tags are written back from their checked value,
    ``#EXTINF`` titles, comments and unknown tags without a URI are dropped.

    RelayRefusal("unsupported") for an unknown tag that carries a URI, a malformed attribute list or a
    URI in an attribute other than ``URI``; RelayRefusal("blocked") for a URI that is not a safe
    public-looking http(s) URL (the address itself is checked when the relay fetches it).
    """

    def relay_for(uri: str, kind: str) -> str:
        if not uri or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in uri):
            raise RelayRefusal("unsupported", "Malformed URI in HLS playlist")
        try:
            absolute = urljoin(base_url, uri)
        except ValueError:
            raise RelayRefusal("unsupported", "Malformed URI in HLS playlist") from None
        if not is_safe_stream_url(absolute):
            raise RelayRefusal("blocked", "HLS URI is not a public http(s) URL")
        return register(absolute, kind, _url_ext(absolute))

    def attrs_out(attrs: list[tuple[str, str, bool]], uri_kind: str | None) -> str:
        parts = []
        for name, value, quoted in attrs:
            if name == "URI":
                if uri_kind is None or not quoted:
                    raise RelayRefusal("unsupported", "URI attribute where none is allowed")
                value = relay_for(value, uri_kind)
            elif "URI" in name or "//" in value or "=" in value:
                raise RelayRefusal("unsupported", f"URI-like attribute {name}")
            parts.append(f'{name}="{value}"' if quoted else f"{name}={value}")
        return ",".join(parts)

    out: list[str] = []
    next_is_variant = False
    for raw in _LINE_SPLIT_RE.split(text):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("#"):
            out.append(relay_for(line, "playlist" if next_is_variant else "segment"))
            next_is_variant = False
            continue
        tag, sep, rest = line.partition(":")
        tag_u = tag.upper()
        if tag_u == "#EXTINF":
            m = _EXTINF_RE.fullmatch(line)
            if not m:
                raise RelayRefusal("unsupported", "Malformed #EXTINF")
            out.append(f"#EXTINF:{m.group(1)},")
        elif tag in _HLS_FLAG_TAGS and not sep:
            out.append(tag)
        elif tag in _HLS_VALUE_TAGS and sep:
            if not _HLS_VALUE_TAGS[tag].fullmatch(rest):
                raise RelayRefusal("unsupported", f"Malformed {tag}")
            out.append(f"{tag}:{rest}")
        elif tag in _HLS_URI_TAGS and sep:
            attrs = parse_hls_attributes(rest)
            if tag in ("#EXT-X-KEY", "#EXT-X-SESSION-KEY"):
                method = dict((a[0], a[1]) for a in attrs).get("METHOD", "")
                has_uri = any(a[0] == "URI" for a in attrs)
                if method != "NONE" and not has_uri:
                    raise RelayRefusal("unsupported", "Encrypted HLS without a key URI")
            out.append(f"{tag}:{attrs_out(attrs, _HLS_URI_TAGS[tag])}")
        elif tag in _HLS_ATTR_TAGS and sep:
            out.append(f"{tag}:{attrs_out(parse_hls_attributes(rest), None)}")
            if tag == "#EXT-X-STREAM-INF":
                next_is_variant = True
        elif tag_u in _HLS_DROPPED_TAGS:
            continue
        elif tag_u.startswith("#EXT"):
            if "URI" in line.upper() or "://" in line:
                raise RelayRefusal("unsupported", f"Unknown HLS tag with a URI: {tag[:40]}")
            continue  # unknown tag without a URI: dropped
        else:
            continue  # comment
    if not out or out[0] != "#EXTM3U":
        raise RelayRefusal("unsupported", "Not an HLS playlist")
    if any(len(line.encode("utf-8")) > MAX_HLS_LINE for line in out):
        raise RelayRefusal("unsupported", "HLS line longer than FFmpeg reads")
    if next_is_variant:
        raise RelayRefusal("unsupported", "#EXT-X-STREAM-INF without a URI")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------------------------------
# The relay
# ---------------------------------------------------------------------------------------------------

class IcyStripper:
    """Removes the ICY metadata blocks interleaved every ``metaint`` bytes, as FFmpeg's http.c does
    before any demuxer sees the data, so the relay sniffs exactly what FFmpeg will probe."""

    def __init__(self, metaint: int) -> None:
        self.metaint = metaint
        self._left = metaint
        self._skip = 0
        self._need_len = False

    def feed(self, data: bytes) -> bytes:
        if not self.metaint:
            return bytes(data)
        out = bytearray()
        i, n = 0, len(data)
        while i < n:
            if self._skip:
                k = min(self._skip, n - i)
                self._skip -= k
                i += k
                if not self._skip:
                    self._left = self.metaint
            elif self._need_len:
                self._skip = data[i] * 16
                self._need_len = False
                i += 1
                if not self._skip:
                    self._left = self.metaint
            else:
                k = min(self._left, n - i)
                out += data[i:i + k]
                self._left -= k
                i += k
                if not self._left:
                    self._need_len = True
        return bytes(out)


def _proc_tcp_addr(ip: str, port: int) -> str | None:
    try:
        packed = socket.inet_aton(ip)
    except OSError:
        return None
    val = int.from_bytes(packed, sys.byteorder)
    return f"{val:08X}:{port:04X}"


def _proc_tcp6_v4mapped_addr(ip: str, port: int) -> str | None:
    try:
        packed = socket.inet_aton(ip)
    except OSError:
        return None
    val = int.from_bytes(packed, sys.byteorder)
    mapped_word = int.from_bytes(b"\x00\x00\xff\xff", sys.byteorder)
    return f"0000000000000000{mapped_word:08X}{val:08X}:{port:04X}"


def _scan_proc_tcp(path: str, want_local: str, want_remote: str) -> int | None:
    try:
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            next(fh, None)  # skip header
            for line in fh:
                parts = line.split()
                if len(parts) < 8:
                    continue
                if parts[1] == want_local and parts[2] == want_remote and parts[3] != "06":
                    return int(parts[7])
    except (OSError, ValueError):
        return None
    return None


def _linux_peer_uid(
    peer_ip: str,
    peer_port: int,
    local_ip: str,
    local_port: int,
    proc_net_tcp_path: str = "/proc/net/tcp",
) -> int | None:
    """Return the Linux socket owner UID for a loopback TCP peer, or None if unknown."""
    if peer_ip != "127.0.0.1" or local_ip != "127.0.0.1":
        return None
    want_local = _proc_tcp_addr(peer_ip, peer_port)
    want_remote = _proc_tcp_addr(local_ip, local_port)
    if not want_local or not want_remote:
        return None
    uid = _scan_proc_tcp(proc_net_tcp_path, want_local, want_remote)
    if uid is not None or proc_net_tcp_path != "/proc/net/tcp":
        return uid
    want_local6 = _proc_tcp6_v4mapped_addr(peer_ip, peer_port)
    want_remote6 = _proc_tcp6_v4mapped_addr(local_ip, local_port)
    if want_local6 and want_remote6:
        return _scan_proc_tcp("/proc/net/tcp6", want_local6, want_remote6)
    return None


class StreamRelay:
    """One play's relay. :meth:`start` returns the URL to hand mpv; :meth:`stop` ends everything."""

    def __init__(
        self,
        upstream_url: str,
        *,
        on_error: Callable[[str], None] | None = None,
        opener: Callable[..., net.StreamResponse] | None = None,
        proc_net_tcp_path: str = "/proc/net/tcp",
    ) -> None:
        self._upstream = upstream_url
        self._on_error = on_error
        self._opener = opener or net.open_stream
        self._proc_net_tcp_path = proc_net_tcp_path
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._routes: OrderedDict[int, _Route] = OrderedDict()
        self._route_ids: dict[tuple[str, str], int] = {}
        self._next_id = 1
        self._listener: socket.socket | None = None
        self._port = 0
        self._stopped = threading.Event()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._active: set = set()
        self._reported = False
        self._resolved_entry: str | None = None   # the media URL a .pls/.m3u entry route resolved to
        self.entry_url = ""

    # ------------------------------------------------------------------ lifecycle
    @property
    def port(self) -> int:
        return self._port

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self._port}/"

    def start(self) -> str:
        if not is_safe_stream_url(self._upstream):
            raise RelayRefusal("blocked", "Unsafe stream URL")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(16)
            srv.settimeout(0.5)
        except OSError:
            srv.close()
            raise
        self._listener = srv
        self._port = srv.getsockname()[1]
        self.entry_url = self._register(self._upstream, "entry", "")
        threading.Thread(target=self._accept_loop, name="erm-relay", daemon=True).start()
        return self.entry_url

    def stop(self) -> None:
        """Closes the listener and every open connection (both sides). Never blocks for long."""
        self._stopped.set()
        srv, self._listener = self._listener, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._lock:
            active = list(self._active)
        for obj in active:
            if isinstance(obj, net.StreamResponse):
                obj.abort()
            else:
                try:
                    socket.socket.shutdown(obj, socket.SHUT_RDWR)
                except (OSError, ValueError, TypeError):
                    pass

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    # ------------------------------------------------------------------ routes
    def _mac(self, route_id: int) -> str:
        return hmac.new(self._key, f"route:{route_id}".encode(), hashlib.sha256).hexdigest()[:MAC_HEX]

    def _register(self, url: str, kind: str, ext: str) -> str:
        if kind == "entry":
            name = "stream"
        elif kind == "playlist":
            name = "p.m3u8"
        elif kind == "key":
            name = "k"
        else:
            # a raw route never looks like a playlist to FFmpeg: media extensions only
            name = f"s.{ext}" if ext in _MEDIA_EXTS else "s"
        with self._lock:
            rid = self._route_ids.get((url, kind))
            if rid is None or rid not in self._routes:
                rid = self._next_id
                self._next_id += 1
                self._routes[rid] = _Route(url, kind, name)
                self._route_ids[(url, kind)] = rid
                self._evict_locked()
            else:
                self._routes.move_to_end(rid)
        return f"http://127.0.0.1:{self._port}/r/{rid}/{self._mac(rid)}/{name}"

    def _evict_locked(self) -> None:
        # least recently used first; the entry route stays for the whole play
        while len(self._routes) > MAX_ROUTES:
            for old_id, old in self._routes.items():
                if old.kind != "entry":
                    break
            else:
                return
            del self._routes[old_id]
            if self._route_ids.get((old.url, old.kind)) == old_id:
                del self._route_ids[(old.url, old.kind)]

    def _lookup(self, target: str) -> _Route | None:
        prefix = f"http://127.0.0.1:{self._port}/"
        if target.startswith("http://"):
            # absolute form (mpv's --http-proxy points here): only our own authority
            if not target.startswith(prefix):
                return None
            target = target[len(prefix) - 1:]
        m = _PATH_RE.fullmatch(target)
        if not m:
            return None
        rid = int(m.group(1))
        ok = hmac.compare_digest(self._mac(rid).encode(), m.group(2).encode())
        with self._lock:
            route = self._routes.get(rid)
            if ok and route is not None:
                self._routes.move_to_end(rid)
        if not ok or route is None or route.name != m.group(3):
            return None
        return route

    # ------------------------------------------------------------------ server
    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            srv = self._listener
            if srv is None:
                return
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stopped.is_set():
                    return
                time.sleep(0.05)
                continue
            try:
                if not self._slots.acquire(blocking=False):
                    try:
                        conn.settimeout(1.0)
                        conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                     b"Connection: close\r\n\r\n")
                    except OSError:
                        pass
                    conn.close()
                    continue
                try:
                    threading.Thread(target=self._handle, args=(conn,), name="erm-relay-conn",
                                     daemon=True).start()
                except Exception:  # noqa: BLE001 - e.g. RuntimeError: can't start new thread
                    self._slots.release()
                    conn.close()
            except Exception:  # noqa: BLE001 - the accept loop must survive anything
                try:
                    conn.close()
                except OSError:
                    pass

    def _track(self, obj) -> None:
        with self._lock:
            self._active.add(obj)
        if self._stopped.is_set():
            self.stop()

    def _untrack(self, obj) -> None:
        with self._lock:
            self._active.discard(obj)

    def _peer_allowed(self, conn: socket.socket) -> bool:
        """Bind loopback relay access to the current effective OS user on Linux."""
        if not sys.platform.startswith("linux"):
            return True
        my_uid = os.geteuid() if hasattr(os, "geteuid") else (os.getuid() if hasattr(os, "getuid") else None)
        if my_uid is None:
            return True
        try:
            peer_ip, peer_port = conn.getpeername()[:2]
            local_ip, local_port = conn.getsockname()[:2]
        except OSError:
            return False
        uid = _linux_peer_uid(peer_ip, peer_port, local_ip, local_port, self._proc_net_tcp_path)
        return uid is not None and uid == my_uid

    @staticmethod
    def _drain_before_close(conn: socket.socket) -> None:
        try:
            conn.shutdown(socket.SHUT_WR)
            conn.setblocking(False)
            for _ in range(4):
                if not conn.recv(4096):
                    break
        except OSError:
            pass

    def _handle(self, conn: socket.socket) -> None:
        state = {"sent": False}
        try:
            self._track(conn)
            if not self._peer_allowed(conn):
                self._simple(conn, 403, "Forbidden", state)
                self._drain_before_close(conn)
                return
            parsed = self._read_request(conn)
            if parsed is None:
                self._simple(conn, 400, "Bad Request", state)
                return
            method, target, req_headers = parsed
            if method not in ("GET", "HEAD"):
                self._simple(conn, 405, "Method Not Allowed", state, extra="Allow: GET, HEAD\r\n")
                return
            route = self._lookup(target)
            if route is None:
                self._simple(conn, 404, "Not Found", state)
                return
            conn.settimeout(DOWNSTREAM_SEND_TIMEOUT)
            try:
                self._serve(conn, method, route, req_headers, state)
            except RelayRefusal as ref:
                self._report(ref.code)
                self._simple(conn, 502, "Bad Gateway", state)
            except net.FetchError as err:
                if err.kind in ("blocked_host", "invalid_url"):
                    self._report("blocked")
                self._simple(conn, 502, "Bad Gateway", state)
        except Exception:  # noqa: BLE001 - a relay connection must never take the app down
            pass
        finally:
            self._untrack(conn)
            try:
                conn.close()
            except OSError:
                pass
            self._slots.release()

    def _report(self, code: str) -> None:
        if self._reported or self._stopped.is_set():
            return
        self._reported = True
        cb = self._on_error
        if cb is not None:
            try:
                cb(code)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _read_request(conn: socket.socket) -> tuple[str, str, dict[str, str]] | None:
        buf = bytearray()
        deadline = time.monotonic() + REQUEST_HEAD_TIMEOUT   # one deadline: a dripping client cannot hold a slot
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_REQUEST_HEAD:
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                conn.settimeout(left)
                data = conn.recv(4096)
            except OSError:
                return None
            if not data:
                return None
            buf += data
        head = bytes(buf[: buf.index(b"\r\n\r\n")])
        if len(head) > MAX_REQUEST_HEAD:
            return None
        lines = head.split(b"\r\n")
        m = _REQUEST_LINE_RE.fullmatch(lines[0])
        if not m:
            return None
        headers: dict[str, str] = {}
        for line in lines[1:65]:
            name, sep, value = line.partition(b":")
            if not sep:
                return None
            headers[name.strip().decode("latin-1").lower()] = value.strip().decode("latin-1")
        return m.group(1).decode(), m.group(2).decode("latin-1"), headers

    @staticmethod
    def _simple(conn, code: int, reason: str, state: dict, extra: str = "") -> None:
        if state.get("sent"):
            return
        state["sent"] = True
        try:
            conn.sendall(f"HTTP/1.1 {code} {reason}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n"
                         .encode("latin-1"))
        except OSError:
            pass

    # ------------------------------------------------------------------ serving
    def _open(self, url: str, rng: str | None, icy: bool) -> net.StreamResponse:
        if self._stopped.is_set():
            raise net.FetchError("network", "Relay stopped")
        headers = {"User-Agent": net.USER_AGENT}
        if rng:
            headers["Range"] = rng
        if icy:
            headers["Icy-MetaData"] = "1"
        resp = self._opener(url, headers=headers)
        self._track(resp)
        return resp

    def _close(self, resp: net.StreamResponse) -> None:
        self._untrack(resp)
        resp.close()

    def _read_small(self, url: str, cap: int) -> tuple[bytes, str]:
        """``(body, final_url)`` of a whole small answer (playlist, key) under one deadline."""
        resp = self._open(url, None, False)
        try:
            if resp.status == 416:
                raise net.FetchError("http_status", "HTTP 416", status=416)
            with resp.deadline(BOUNDED_READ_TIMEOUT):
                try:
                    body = resp.read_bounded(cap)
                except net.FetchError as err:
                    if err.kind == "too_large":
                        raise RelayRefusal("unsupported", "Playlist or key too large") from None
                    raise
            return body, resp.url
        finally:
            self._close(resp)

    def _serve(self, conn, method: str, route: _Route, req_headers: dict[str, str], state: dict) -> None:
        rng = req_headers.get("range", "").strip()
        rng = rng if _RANGE_RE.fullmatch(rng) else None
        icy = req_headers.get("icy-metadata", "").strip() == "1"
        if route.kind == "playlist":
            body, final = self._read_small(route.url, MAX_PLAYLIST_BYTES)
            text = decode_text(body)
            if classify_text(text) != "hls":
                raise RelayRefusal("unsupported", "HLS variant is not an HLS playlist")
            self._send_playlist(conn, method, rewrite_hls(text, final, self._register), state)
            return
        if route.kind == "key":
            body, _final = self._read_small(route.url, MAX_KEY_BYTES)
            self._send_head(conn, 200, ["Content-Type: application/octet-stream",
                                        f"Content-Length: {len(body)}"], state)
            if method == "GET":
                conn.sendall(body)
            return
        budget = {"left": MAX_ENTRIES_TRIED}
        if route.kind == "entry":
            resolved = self._resolved_entry
            if resolved:
                # a .pls/.m3u resolved before: seeks and reconnects go straight to that media URL
                self._serve_media(conn, method, resolved, rng, icy, state, allow_playlist=False, depth=1,
                                  budget=budget, entry=False)
                return
        self._serve_media(conn, method, route.url, rng, icy and route.kind == "entry", state,
                          allow_playlist=route.kind == "entry", depth=0, budget=budget, entry=route.kind == "entry")

    def _serve_media(self, conn, method, url, rng, icy, state, *, allow_playlist: bool, depth: int,
                     budget: dict, entry: bool) -> None:
        requested_start = int(_RANGE_RE.fullmatch(rng).group(1)) if rng else 0
        if allow_playlist and _url_ext(url) == "mpd":
            raise RelayRefusal("dash", "DASH manifests are not supported")
        resp = self._open(url, rng, icy)
        try:
            ctype = _media_type(resp.headers)
            if ctype in _DASH_TYPES or _url_ext(resp.url) == "mpd":
                raise RelayRefusal("dash", "DASH manifests are not supported")
            if resp.status == 416:
                cr = _clean_value(resp.headers.get("content-range", ""))
                lines = [f"Content-Range: {cr}"] if _CONTENT_RANGE_416_RE.fullmatch(cr) else []
                self._send_head(conn, 416, lines + ["Content-Length: 0"], state)
                return
            if resp.status == 206:
                m = _CONTENT_RANGE_RE.fullmatch(_clean_value(resp.headers.get("content-range", "")))
                if not m or int(m.group(1)) != requested_start or int(m.group(2)) < int(m.group(1)):
                    raise net.FetchError("protocol", "Content-Range does not match the request")
            manifest_type = _is_manifest_type(ctype)
            metaint = self._icy_metaint(resp, icy)
            stripper = IcyStripper(metaint)
            prefix = b""
            # what FFmpeg probes is the start of a body (after ICY blocks are removed and ID3v2 tags
            # skipped): never hand it a playlist, manifest or markup it could follow by itself. HLS
            # segments are always checked.
            if resp.status == 200 or requested_start == 0 or not allow_playlist or manifest_type:
                with resp.deadline(BOUNDED_READ_TIMEOUT):
                    prefix, media, skip = self._read_prefix(resp, stripper)
                head = media[skip:] if skip is not None else b""
                textual = skip is not None and (looks_like_text(head) or has_manifest_marker(head))
                if textual or manifest_type:
                    if not allow_playlist or requested_start != 0 or skip:
                        raise RelayRefusal("unsupported", "Playlist or manifest where audio was expected")
                    if not textual:
                        raise RelayRefusal("unsupported", "Playlist type without a playlist")
                    with resp.deadline(BOUNDED_READ_TIMEOUT):
                        try:
                            rest = resp.read_bounded(MAX_PLAYLIST_BYTES - len(prefix))
                        except net.FetchError as err:
                            if err.kind == "too_large":
                                raise RelayRefusal("unsupported", "Playlist too large") from None
                            raise
                    body = media + stripper.feed(rest)
                    final = resp.url
                    self._close(resp)
                    self._serve_text(conn, method, final, body, rng, icy, state, depth, budget, entry, ctype)
                    return
            if entry and depth > 0:
                with self._lock:
                    if self._resolved_entry is None:
                        # seeks/reconnects of this play go straight to the entry the playlist named
                        self._resolved_entry = resp.url
            self._pump(conn, method, resp, prefix, state, metaint)
        finally:
            self._close(resp)

    @staticmethod
    def _icy_metaint(resp: net.StreamResponse, requested: bool) -> int:
        """The ICY metadata interval mpv will get (0 for none). An interval nobody asked for, or one
        outside 1024..1000000, refuses the stream (FFmpeg would strip blocks the relay cannot see)."""
        raw = resp.headers.get("icy-metaint")
        if raw is None:
            return 0
        val = _clean_value(raw, 16)
        if not requested or not re.fullmatch(r"\d{1,7}", val) or not (MIN_ICY_METAINT <= int(val) <= MAX_ICY_METAINT):
            raise RelayRefusal("unsupported", "Unexpected ICY metadata interval")
        return int(val)

    def _read_prefix(self, resp: net.StreamResponse, stripper: IcyStripper) -> tuple[bytes, bytes, int | None]:
        """``(raw, media, skip)``: the first raw bytes of the body (sent on to mpv unchanged), the same
        bytes without ICY metadata blocks (what FFmpeg probes), and where the content after any ID3v2
        tags starts in ``media`` (None when the tags are too long for FFmpeg's probe to look past them).
        One pass, at most ``ID3_SKIP_CAP`` + 1 MiB raw bytes; each tag header is looked at once."""
        raw = bytearray()
        media = bytearray()
        raw_cap = ID3_SKIP_CAP + SNIFF_BYTES + (1 << 20)

        def fill(n: int) -> None:
            while len(media) < n:
                data = resp.read(min(CHUNK, n - len(media)))
                if not data:
                    return
                raw.extend(data)
                if len(raw) > raw_cap:
                    raise RelayRefusal("unsupported", "Stream start is mostly metadata")
                media.extend(stripper.feed(data))

        pos = 0
        for tag in range(MAX_ID3_TAGS + 1):
            fill(pos + 10)
            head = bytes(media[pos:pos + 10])
            # a real ID3v2 header, as FFmpeg's ff_id3v2_match() checks it
            if (len(head) < 10 or head[:3] != b"ID3" or head[3] == 0xFF or head[4] == 0xFF
                    or any(b >= 0x80 for b in head[6:10])):
                break
            if tag == MAX_ID3_TAGS:
                raise RelayRefusal("unsupported", "Too many ID3v2 tags")
            size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
            pos += 10 + size + (10 if head[5] & 0x10 else 0)
            if pos > ID3_SKIP_CAP:
                return bytes(raw), bytes(media), None
        fill(pos + SNIFF_BYTES)
        return bytes(raw), bytes(media), min(pos, len(media))

    def _serve_text(self, conn, method, final_url, body, rng, icy, state, depth, budget, entry,
                    ctype: str = "") -> None:
        text = decode_text(body)
        kind = classify_text(text, ctype, _url_ext(final_url))
        if kind == "hls":
            self._send_playlist(conn, method, rewrite_hls(text, final_url, self._register), state)
            return
        if kind == "dash":
            raise RelayRefusal("dash", "DASH manifests are not supported")
        if kind not in ("pls", "m3u") or depth >= MAX_PLAYLIST_DEPTH:
            raise RelayRefusal("unsupported", "Unsupported playlist or manifest")
        blocked = False
        for item in playlist_entries(text, kind):
            if budget["left"] <= 0 or self._stopped.is_set():
                break
            budget["left"] -= 1
            try:
                absolute = urljoin(final_url, item)
            except ValueError:
                continue
            if not is_safe_stream_url(absolute):
                blocked = True
                continue
            try:
                self._serve_media(conn, method, absolute, rng, icy, state, allow_playlist=True,
                                  depth=depth + 1, budget=budget, entry=entry)
                return
            except RelayRefusal as ref:
                if state.get("sent"):
                    raise
                if ref.code == "blocked":
                    blocked = True
            except net.FetchError as err:
                if state.get("sent"):
                    raise
                if err.kind in ("blocked_host", "invalid_url"):
                    blocked = True
        raise RelayRefusal("blocked" if blocked else "no_entry", "No playable playlist entry")

    def _send_playlist(self, conn, method: str, text: str, state: dict) -> None:
        data = text.encode("utf-8")
        self._send_head(conn, 200, ["Content-Type: application/vnd.apple.mpegurl",
                                    f"Content-Length: {len(data)}"], state)
        if method == "GET":
            conn.sendall(data)

    def _send_head(self, conn, status: int, lines: list[str], state: dict) -> None:
        reason = {200: "OK", 206: "Partial Content", 416: "Range Not Satisfiable"}.get(status, "OK")
        head = f"HTTP/1.1 {status} {reason}\r\n" + "".join(f"{ln}\r\n" for ln in lines) + "Connection: close\r\n\r\n"
        state["sent"] = True
        conn.sendall(head.encode("latin-1", "replace"))

    @staticmethod
    def response_headers(resp: net.StreamResponse, metaint: int = 0) -> list[str]:
        """The allowlisted, cleaned headers for mpv (``icy-metaint`` only as checked by _icy_metaint)."""
        h = resp.headers
        out: list[str] = []
        ctype = _clean_value(h.get("content-type", ""), 128).lower()
        base = ctype.split(";", 1)[0].strip()
        if _RAW_CONTENT_TYPE_RE.fullmatch(base) and not _is_manifest_type(base):
            out.append(f"Content-Type: {base}")
        else:
            out.append("Content-Type: application/octet-stream")
        if resp.length is not None and not resp.chunked:
            out.append(f"Content-Length: {resp.length}")
        if resp.status == 206:
            cr = _clean_value(h.get("content-range", ""))
            if _CONTENT_RANGE_RE.fullmatch(cr):
                out.append(f"Content-Range: {cr}")
        ar = _clean_value(h.get("accept-ranges", ""), 16).lower()
        if ar in ("bytes", "none"):
            out.append(f"Accept-Ranges: {ar}")
        if metaint:
            out.append(f"icy-metaint: {metaint}")
        br = _clean_value(h.get("icy-br", ""), 16)
        if re.fullmatch(r"\d{1,6}(,\d{1,6}){0,3}", br):
            out.append(f"icy-br: {br}")
        for name in ("icy-name", "icy-genre", "icy-description"):
            val = _clean_value(h.get(name, ""))
            if val:
                out.append(f"{name}: {val}")
        return out

    def _pump(self, conn, method: str, resp: net.StreamResponse, prefix: bytes, state: dict,
              metaint: int = 0) -> None:
        # A body of unknown length goes to mpv chunked: FFmpeg treats a plain end of connection as a
        # premature end (and reconnects), the 0-chunk marks a real end. An upstream failure ends the
        # connection without that terminator, so mpv's reconnect logic still sees a dropped stream.
        chunked = resp.length is None
        lines = self.response_headers(resp, metaint) + (["Transfer-Encoding: chunked"] if chunked else [])
        self._send_head(conn, resp.status, lines, state)
        if method != "GET":
            return

        def send(data: bytes) -> None:
            if chunked:
                conn.sendall(b"%x\r\n" % len(data) + data + b"\r\n")
            else:
                conn.sendall(data)   # blocks while mpv's cache is full: backpressure
        try:
            if prefix:
                send(prefix)
            while not self._stopped.is_set():
                data = resp.read(CHUNK)  # waits at most the idle timeout
                if not data:
                    if chunked:
                        conn.sendall(b"0\r\n\r\n")
                    break
                send(data)
        except (OSError, net.FetchError):
            pass
