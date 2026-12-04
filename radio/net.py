"""One hardened HTTPS client for every web request Earth Radio Map makes.

Used for the Radio Browser directory, Topic Search providers and map tiles. Each request:

- accepts only ``https://`` URLs (printable ASCII, no userinfo, at most ``MAX_URL_CHARS``);
- resolves the host once (bounded in time), refuses the whole request if ANY answer is not a
  plainly public address (private, loopback, link-local, CGNAT, multicast, reserved, documentation,
  NAT64/6to4/Teredo; IPv4-mapped addresses are judged by their IPv4 part), and connects to the
  checked IP literal — no second lookup, so DNS rebinding cannot redirect the connection; TLS keeps
  SNI and the system certificate check for the real host name;
- follows redirects itself (at most ``max_redirects``), validating and pinning every hop, and an
  optional ``allow_host`` callback limits which hosts any hop may reach;
- runs under ONE overall deadline covering DNS, connect, TLS handshake, request, status line,
  headers and body; a watchdog shuts the socket down at the deadline, so a server that drips bytes
  cannot stretch it;
- caps status line + headers (``MAX_HEADER_BYTES``) and the body (``max_bytes``), never decodes
  compressed bodies (``Accept-Encoding: identity``; any other ``Content-Encoding`` is refused).

Also offers :func:`host_is_public` for the mpv stream pre-check (see ``mpv_player``) and
:func:`open_stream`, the streaming variant the local stream relay (``radio/relay.py``) uses for every
audio connection: ``http``/``https``, the same address policy, pinning and redirect validation (at most
5 hops), one deadline up to the end of the headers, then an idle timeout per read and no size cap.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
import socket
import ssl
import threading
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit

MAX_URL_CHARS = 2048
MAX_HEADER_BYTES = 64 * 1024
USER_AGENT = "EarthRadioMap/0.7.12 (Omarchy Plugin; https://github.com/uBruckhaus/omarchy-earth-radio-map)"

_URL_SAFE_RE = re.compile(r"[\x21-\x7e]+")

_BLOCKED_V4_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
        "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    )
)
_BLOCKED_V6_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "::/128", "::1/128", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001::/32",
        "2001:db8::/32", "2002::/16", "3fff::/20", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
    )
)


class FetchError(Exception):
    """A refused or failed request. ``kind``: invalid_url | blocked_host | timeout | network |
    http_status | too_large | too_many_redirects | protocol."""

    def __init__(self, kind: str, detail: str = "", status: int = 0) -> None:
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail
        self.status = status


def is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for every address that is not plainly public."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        else:
            if any(ip in net for net in _BLOCKED_V6_NETS):
                return True
            if ip.sixtofour is not None or ip.teredo is not None:
                return True
    if (not ip.is_global or ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified):
        return True
    nets = _BLOCKED_V4_NETS if isinstance(ip, ipaddress.IPv4Address) else _BLOCKED_V6_NETS
    return any(ip in net for net in nets)


def _resolve(host: str, port: int, timeout: float) -> list:
    """``getaddrinfo`` bounded by ``timeout`` (it has none of its own); runs on a daemon thread."""
    box: dict = {}

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as err:  # noqa: BLE001 - handed to the caller
            box["error"] = err

    t = threading.Thread(target=run, name="erm-dns", daemon=True)
    t.start()
    t.join(max(0.0, timeout))
    if t.is_alive():
        raise FetchError("timeout", f"DNS lookup timed out for {host!r}")
    err = box.get("error")
    if err is not None:
        if isinstance(err, (OSError, UnicodeError, ValueError)):
            raise FetchError("network", f"Could not resolve {host!r}")
        raise err
    return box.get("infos") or []


def _bare_host(host: str) -> str:
    bare = (host or "").strip().rstrip(".").lower()
    # letters, digits, dots, hyphens, underscores (and colons of an IPv6 literal) only: no "\\" or "%" tricks
    if not bare or len(bare) > 253 or not re.fullmatch(r"[a-z0-9._:-]+", bare):
        raise FetchError("invalid_url", "URL must include a valid hostname")
    if bare == "localhost" or bare.endswith((".localhost", ".local", ".internal", ".home.arpa", ".lan")):
        raise FetchError("blocked_host", f"Local host {bare!r} is not allowed")
    return bare


def resolve_public(host: str, port: int, timeout: float) -> str:
    """The first checked address of ``host``; FetchError when any answer is not public."""
    return resolve_public_all(host, port, timeout)[0]


def resolve_public_all(host: str, port: int, timeout: float) -> list[str]:
    """Every checked address of ``host`` (at most 8); FetchError when any answer is not public."""
    bare = _bare_host(host)
    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        addrs.append(ipaddress.ip_address(bare))
    except ValueError:
        labels = bare.split(".")
        if labels and all(re.fullmatch(r"(0x[0-9a-f]*|[0-9]+)", lbl) for lbl in labels):
            raise FetchError("blocked_host", "Non-standard numeric IPv4 literal") from None
        seen: set[str] = set()
        for _fam, _type, _proto, _canon, sockaddr in _resolve(bare, port, timeout):
            ip_str = str(sockaddr[0]).split("%", 1)[0]
            if ip_str in seen:
                continue
            seen.add(ip_str)
            try:
                addrs.append(ipaddress.ip_address(ip_str))
            except ValueError:
                raise FetchError("blocked_host", f"Unrecognised address for {bare!r}") from None
    if not addrs:
        raise FetchError("network", f"No addresses for {bare!r}")
    for ip in addrs:
        if is_blocked_ip(ip):
            raise FetchError("blocked_host", f"{bare!r} resolves to a non-public address")
    return [str(ip) for ip in addrs[:8]]


def host_is_public(url: str, timeout: float = 4.0) -> bool:
    """True when the http(s) URL's host is a public address or resolves only to public ones."""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in ("http", "https"):
            return False
        if parts.port == 0:
            return False
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        resolve_public(parts.hostname or "", port, timeout)
        return True
    except (FetchError, ValueError, OSError):
        return False


def _check_url(url: object, schemes: tuple[str, ...] = ("https",)) -> tuple[str, str, int, str]:
    """``(url_text, host, port, request_target)`` for a valid URL of ``schemes``, else FetchError."""
    if not isinstance(url, str):
        raise FetchError("invalid_url", "URL must be text")
    text = url.strip()
    if not text or len(text) > MAX_URL_CHARS or not _URL_SAFE_RE.fullmatch(text):
        raise FetchError("invalid_url", "URL is empty, too long or has spaces/control/non-ASCII characters")
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        has_userinfo = parts.username is not None or parts.password is not None
        port = parts.port
        host = parts.hostname or ""
    except ValueError as err:
        raise FetchError("invalid_url", f"Malformed URL: {err}") from None
    if scheme not in schemes:
        raise FetchError("invalid_url", f"Only {'/'.join(schemes)} URLs are allowed")
    if has_userinfo:
        raise FetchError("invalid_url", "URLs with credentials are not allowed")
    if port == 0:
        raise FetchError("invalid_url", "Port 0 is not allowed")
    host = _bare_host(host)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    return text, host, port or (443 if scheme == "https" else 80), target


class _DeadlineWatchdog:
    """Shuts the watched socket down at the deadline, waking any blocking recv/send/handshake.
    Never closes it (a closed descriptor number could be reused by another thread)."""

    def __init__(self, seconds: float) -> None:
        self._lock = threading.Lock()
        self._sock = None
        self.fired = False
        self._timer = threading.Timer(max(0.0, float(seconds)), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, sock) -> None:
        with self._lock:
            self._sock = sock
            if self.fired:
                self._kill(sock)

    def unwatch(self, sock) -> None:
        with self._lock:
            if self._sock is sock:
                self._sock = None

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            if self._sock is not None:
                self._kill(self._sock)

    @staticmethod
    def _kill(sock) -> None:
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except (OSError, ValueError, TypeError):
            pass

    def cancel(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._sock = None


class _Reader:
    """Reads an answer under the overall deadline; every byte counts against ``raw_cap``."""

    def __init__(self, sock, remaining: Callable[[], float], raw_cap: int) -> None:
        self.sock = sock
        self.remaining = remaining
        self.raw_cap = raw_cap
        self.raw_total = 0
        self.buf = bytearray()
        self.eof = False

    def _fill(self) -> bool:
        if self.eof:
            return False
        self.sock.settimeout(self.remaining())
        try:
            data = self.sock.recv(16384)
        except socket.timeout:
            raise FetchError("timeout", "Read timed out") from None
        except (OSError, ssl.SSLError) as err:
            raise FetchError("network", f"Read failed: {err}") from None
        if not data:
            self.eof = True
            return False
        self.raw_total += len(data)
        if self.raw_total > self.raw_cap:
            raise FetchError("too_large", "Response is too large")
        self.buf += data
        return True

    def read_line(self, limit: int) -> bytes:
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                if i > limit:
                    raise FetchError("too_large", "Response line is too long")
                line = bytes(self.buf[:i])
                del self.buf[: i + 1]
                return line[:-1] if line.endswith(b"\r") else line
            if len(self.buf) > limit:
                raise FetchError("too_large", "Response line is too long")
            if not self._fill():
                raise FetchError("network", "Connection closed mid-response")

    def read_upto(self, n: int) -> bytes:
        while len(self.buf) < n and self._fill():
            pass
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def _read_head(reader: _Reader, allow_icy: bool = False) -> tuple[int, dict[str, str]]:
    used = 0
    status_line = reader.read_line(MAX_HEADER_BYTES)
    used += len(status_line) + 2
    # SHOUTcast v1 servers answer "ICY 200 OK" (an HTTP/1.0 answer in all but name): streams only
    status_re = rb"(?:HTTP/1\.[01]|ICY) (\d{3})(?: .*)?" if allow_icy else rb"HTTP/1\.[01] (\d{3})(?: .*)?"
    m = re.fullmatch(status_re, status_line)
    if not m:
        raise FetchError("protocol", "Malformed HTTP status line")
    headers: dict[str, str] = {}
    while True:
        line = reader.read_line(max(0, MAX_HEADER_BYTES - used))
        used += len(line) + 2
        if used > MAX_HEADER_BYTES:
            raise FetchError("too_large", "Response headers are too large")
        if not line:
            break
        name, sep, value = line.partition(b":")
        if not sep or not name or name != name.strip():
            raise FetchError("protocol", "Malformed HTTP header")
        key = name.decode("latin-1").lower()
        val = value.strip().decode("latin-1")
        if key in ("content-length", "transfer-encoding", "content-encoding") and key in headers \
                and headers[key] != val:
            raise FetchError("protocol", f"Conflicting {key} headers")
        headers[key] = val
    return int(m.group(1)), headers


def _read_body(reader: _Reader, headers: dict[str, str], max_bytes: int, allow_truncate: bool) -> bytes:
    def over() -> bytes:
        raise FetchError("too_large", f"Response exceeds {max_bytes} bytes")

    te = headers.get("transfer-encoding", "").strip().lower()
    if te:
        if te != "chunked":
            raise FetchError("protocol", f"Unsupported Transfer-Encoding {te!r}")
        out = bytearray()
        while True:
            size_line = reader.read_line(1024).split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_line):
                raise FetchError("protocol", "Malformed chunk size")
            size = int(size_line, 16)
            if size == 0:
                used = 0
                while True:
                    line = reader.read_line(max(0, MAX_HEADER_BYTES - used))
                    used += len(line) + 2
                    if used > MAX_HEADER_BYTES:
                        raise FetchError("too_large", "Response trailers are too large")
                    if not line:
                        return bytes(out)
            if len(out) + size > max_bytes:
                if not allow_truncate:
                    over()
                out += reader.read_upto(max_bytes - len(out))
                return bytes(out)
            data = reader.read_upto(size)
            if len(data) < size:
                raise FetchError("network", "Connection closed mid-chunk")
            out += data
            if reader.read_line(2):
                raise FetchError("protocol", "Malformed chunk end")
    raw_len = headers.get("content-length")
    if raw_len is not None:
        if not re.fullmatch(r"\d{1,12}", raw_len):
            raise FetchError("protocol", "Malformed Content-Length")
        length = int(raw_len)
        if length > max_bytes:
            if not allow_truncate:
                over()
            return reader.read_upto(max_bytes)
        data = reader.read_upto(length)
        if len(data) < length:
            raise FetchError("network", "Connection closed before the whole response arrived")
        return data
    data = reader.read_upto(max_bytes + 1)
    if len(data) > max_bytes:
        if not allow_truncate:
            over()
        return data[:max_bytes]
    return data


def _host_header(host: str, port: int, default_port: int = 443) -> str:
    h = f"[{host}]" if ":" in host else host
    return h if port == default_port else f"{h}:{port}"


_HEADER_VALUE_RE = re.compile(r"[\x20-\x7e]*")
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9-]+")


def fetch(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    max_bytes: int = 2 * 1024 * 1024,
    timeout: float = 10.0,
    max_redirects: int = 3,
    allow_truncate: bool = False,
    allow_host: Callable[[str], bool] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> bytes:
    """The body of a 200 answer for ``url``; FetchError for everything else (see module doc).

    ``allow_host(host)`` (lower-case, no trailing dot) is asked for the first URL and every redirect
    hop. ``allow_truncate`` returns the first ``max_bytes`` instead of failing on a bigger body.
    """
    if method not in ("GET", "POST"):
        raise ValueError("method must be GET or POST")
    extra: list[str] = []
    for name, value in (headers or {}).items():
        if not _HEADER_NAME_RE.fullmatch(name) or not _HEADER_VALUE_RE.fullmatch(value):
            raise ValueError(f"Invalid header {name!r}")
        if name.lower() in ("host", "content-length", "connection", "accept-encoding", "transfer-encoding"):
            continue
        extra.append(f"{name}: {value}\r\n")
    if not any(h.lower().startswith("user-agent:") for h in extra):
        extra.append(f"User-Agent: {USER_AGENT}\r\n")

    deadline = time.monotonic() + max(0.5, float(timeout))

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise FetchError("timeout", "Request timed out")
        return left

    watchdog = _DeadlineWatchdog(max(0.5, float(timeout)))
    try:
        result = _fetch_hops(url, method, body, extra, max_bytes, max_redirects, allow_truncate,
                             allow_host, ssl_context, remaining, watchdog)
    except (FetchError, OSError, ssl.SSLError, ValueError) as err:
        if watchdog.fired:
            raise FetchError("timeout", "Request timed out") from None
        if isinstance(err, FetchError):
            raise
        raise FetchError("network", str(err)) from None
    finally:
        watchdog.cancel()
    if watchdog.fired:
        raise FetchError("timeout", "Request timed out")
    return result


def _connect_any(ips: list[str], port: int, remaining) -> socket.socket:
    """A TCP connection to the first checked address that answers (IPv6 may be unroutable)."""
    last: Exception | None = None
    for n, ip in enumerate(ips):
        per_try = remaining() if n == len(ips) - 1 else min(remaining(), 4.0)
        try:
            return socket.create_connection((ip, port), timeout=per_try)
        except OSError as err:
            last = err
    if isinstance(last, socket.timeout):
        raise FetchError("timeout", "Connection timed out")
    raise FetchError("network", f"Connection failed: {last}")


def _open_pinned(host: str, port: int, ips: list[str], remaining, ssl_context, watchdog):
    raw = _connect_any(ips, port, remaining)
    watchdog.watch(raw)
    sock = None
    try:
        ctx = ssl_context or ssl.create_default_context()
        sock = ctx.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
        watchdog.watch(sock)
        sock.settimeout(remaining())
        sock.do_handshake()
        return sock
    except BaseException as err:
        for s_ in (sock, raw):
            if s_ is not None:
                watchdog.unwatch(s_)
                try:
                    s_.close()
                except OSError:
                    pass
        if isinstance(err, FetchError):
            raise
        if isinstance(err, socket.timeout):
            raise FetchError("timeout", "TLS handshake timed out") from None
        if isinstance(err, (OSError, ssl.SSLError, ValueError)):
            raise FetchError("network", f"TLS handshake failed: {err}") from None
        raise


def _fetch_hops(url, method, body, extra, max_bytes, max_redirects, allow_truncate, allow_host,
                ssl_context, remaining, watchdog) -> bytes:
    current = url
    for hop in range(max_redirects + 1):
        text, host, port, target = _check_url(current)
        if allow_host is not None and not allow_host(host):
            raise FetchError("blocked_host", f"Host {host!r} is not allowed here")
        ips = resolve_public_all(host, port, remaining())
        payload = body if method == "POST" else None
        head = (
            f"{method} {target} HTTP/1.1\r\n"
            f"Host: {_host_header(host, port)}\r\n"
            + "".join(extra)
            + "Accept-Encoding: identity\r\n"
            + (f"Content-Length: {len(payload)}\r\n" if payload is not None else "")
            + "Connection: close\r\n\r\n"
        ).encode("ascii")
        sock = _open_pinned(host, port, ips, remaining, ssl_context, watchdog)
        try:
            try:
                sock.settimeout(remaining())
                sock.sendall(head + (payload or b""))
            except socket.timeout:
                raise FetchError("timeout", "Request timed out") from None
            except (OSError, ssl.SSLError) as err:
                raise FetchError("network", f"Send failed: {err}") from None
            reader = _Reader(sock, remaining, raw_cap=2 * MAX_HEADER_BYTES + max_bytes + 64 * 1024)
            status, headers = _read_head(reader)
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location", "").strip()
                if not location:
                    raise FetchError("protocol", "Redirect without Location")
                if hop == max_redirects:
                    raise FetchError("too_many_redirects", "Too many redirects")
                if not _URL_SAFE_RE.fullmatch(location) or len(location) > MAX_URL_CHARS:
                    raise FetchError("invalid_url", "Malformed redirect")
                try:
                    current = urljoin(text, location)
                except ValueError:
                    raise FetchError("invalid_url", "Malformed redirect") from None
                if status in (301, 302, 303) and method == "POST":
                    method = "GET"
                continue
            if status != 200:
                raise FetchError("http_status", f"HTTP {status}", status=status)
            ce = headers.get("content-encoding", "").strip().lower()
            if ce not in ("", "identity"):
                raise FetchError("protocol", f"Unexpected Content-Encoding {ce!r}")
            return _read_body(reader, headers, max_bytes, allow_truncate)
        finally:
            watchdog.unwatch(sock)
            try:
                sock.close()
            except OSError:
                pass
    raise FetchError("too_many_redirects", "Too many redirects")



# ---------------------------------------------------------------------------------------------------
# Streaming: the local stream relay's only way out (radio/relay.py)
# ---------------------------------------------------------------------------------------------------

STREAM_SCHEMES = ("http", "https")
STREAM_MAX_REDIRECTS = 5
STREAM_HEAD_TIMEOUT = 15.0
STREAM_IDLE_TIMEOUT = 30.0
_RANGE_RE = re.compile(r"bytes=\d{1,15}-\d{0,15}")


class StreamResponse:
    """An open upstream answer (status 200, 206 or 416) whose body is read piece by piece.

    ``url`` is the final URL after redirects, ``headers`` the lower-cased response headers. Every
    :meth:`read` waits at most the idle timeout; :meth:`abort` may be called from any thread.
    """

    def __init__(self, url: str, status: int, headers: dict[str, str], sock, reader: _Reader) -> None:
        self.url = url
        self.status = status
        self.headers = headers
        self._sock = sock
        self._reader = reader
        self._lock = threading.Lock()
        self._closed = False
        te = headers.get("transfer-encoding", "").strip().lower()
        self.chunked = te == "chunked"
        self.length: int | None = None
        if not self.chunked:
            raw_len = headers.get("content-length")
            if raw_len is not None:
                self.length = int(raw_len)
        if status == 416:
            self.length = 0
            self.chunked = False
        self._left = self.length
        self._chunk_left = 0
        self._done = self.length == 0

    def read(self, n: int = 65536) -> bytes:
        """Up to ``n`` body bytes; ``b""`` at the end. FetchError on timeout or a broken answer."""
        if self._done or n <= 0:
            return b""
        r = self._reader
        if self.chunked:
            if self._chunk_left == 0:
                size_line = r.read_line(1024).split(b";", 1)[0].strip()
                if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_line):
                    raise FetchError("protocol", "Malformed chunk size")
                size = int(size_line, 16)
                if size == 0:
                    used = 0
                    while True:
                        line = r.read_line(max(0, MAX_HEADER_BYTES - used))
                        used += len(line) + 2
                        if used > MAX_HEADER_BYTES:
                            raise FetchError("too_large", "Response trailers are too large")
                        if not line:
                            break
                    self._done = True
                    return b""
                self._chunk_left = size
            want = min(n, self._chunk_left)
            data = self._read_some(want)
            if not data:
                raise FetchError("network", "Connection closed mid-chunk")
            self._chunk_left -= len(data)
            if self._chunk_left == 0 and r.read_line(2):
                raise FetchError("protocol", "Malformed chunk end")
            return data
        if self._left is not None:
            data = self._read_some(min(n, self._left))
            if not data:
                raise FetchError("network", "Connection closed before the whole response arrived")
            self._left -= len(data)
            if self._left == 0:
                self._done = True
            return data
        data = self._read_some(n)
        if not data:
            self._done = True
        return data

    def _read_some(self, n: int) -> bytes:
        r = self._reader
        if not r.buf:
            r._fill()
        out = bytes(r.buf[:n])
        del r.buf[:n]
        return out

    def read_bounded(self, max_bytes: int) -> bytes:
        """The rest of the body, FetchError ``too_large`` past ``max_bytes``."""
        out = bytearray()
        while True:
            data = self.read(min(65536, max_bytes + 1 - len(out)))
            if not data:
                return bytes(out)
            out += data
            if len(out) > max_bytes:
                raise FetchError("too_large", f"Response exceeds {max_bytes} bytes")

    @contextlib.contextmanager
    def deadline(self, seconds: float):
        """One overall deadline for the reads inside the block: at ``seconds`` the connection is shut
        down (a server dripping one byte per idle period cannot stretch a bounded read) and the block
        ends with FetchError ``timeout``."""
        fired = threading.Event()

        def fire() -> None:
            fired.set()
            self.abort()
        timer = threading.Timer(max(0.1, float(seconds)), fire)
        timer.daemon = True
        timer.start()
        try:
            yield
        except FetchError:
            if fired.is_set():
                raise FetchError("timeout", "Read deadline passed") from None
            raise
        finally:
            timer.cancel()
        if fired.is_set():
            raise FetchError("timeout", "Read deadline passed")

    def abort(self) -> None:
        """Wakes a blocked read (any thread); the owner still calls :meth:`close`."""
        try:
            socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
        except (OSError, ValueError, TypeError):
            pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def _open_stream_conn(scheme: str, host: str, port: int, ips: list[str], remaining, ssl_context, watchdog):
    """A pinned connection: TLS (SNI + certificate check for ``host``) for https, plain TCP for http."""
    if scheme == "https":
        return _open_pinned(host, port, ips, remaining, ssl_context, watchdog)
    raw = _connect_any(ips, port, remaining)
    watchdog.watch(raw)
    return raw


def open_stream(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    head_timeout: float = STREAM_HEAD_TIMEOUT,
    idle_timeout: float = STREAM_IDLE_TIMEOUT,
    max_redirects: int = STREAM_MAX_REDIRECTS,
    ssl_context: ssl.SSLContext | None = None,
) -> StreamResponse:
    """GET ``url`` (http or https) under the same address policy as :func:`fetch` and return the open
    answer once its headers are in.

    Every hop is checked by :func:`_check_url`, resolved once by :func:`resolve_public_all` (all answers
    public) and connected by IP; redirects (at most ``max_redirects``) are validated and pinned the same
    way. DNS, connect, TLS, request and the whole header block share one ``head_timeout`` deadline (a
    watchdog ends a dripping header). Afterwards each read waits at most ``idle_timeout``; the body has
    no total cap (live radio never ends), callers read it in bounded pieces.

    Only ``Range`` (``bytes=N-[M]``), ``Icy-MetaData: 1`` and ``User-Agent`` are sent from ``headers``.
    """
    extra: list[str] = []
    ua = USER_AGENT
    for name, value in (headers or {}).items():
        key = name.lower()
        if not isinstance(value, str):
            continue
        if key == "range" and _RANGE_RE.fullmatch(value):
            extra.append(f"Range: {value}\r\n")
        elif key == "icy-metadata" and value == "1":
            extra.append("Icy-MetaData: 1\r\n")
        elif key == "user-agent" and _HEADER_VALUE_RE.fullmatch(value) and 0 < len(value) <= 256:
            ua = value
    extra.append(f"User-Agent: {ua}\r\n")
    extra.append("Accept: */*\r\n")

    deadline = time.monotonic() + max(0.5, float(head_timeout))

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise FetchError("timeout", "Request timed out")
        return left

    watchdog = _DeadlineWatchdog(max(0.5, float(head_timeout)))
    try:
        resp = _stream_hops(url, extra, max_redirects, ssl_context, remaining, watchdog, idle_timeout)
    except (FetchError, OSError, ssl.SSLError, ValueError) as err:
        if watchdog.fired:
            raise FetchError("timeout", "Request timed out") from None
        if isinstance(err, FetchError):
            raise
        raise FetchError("network", str(err)) from None
    finally:
        watchdog.cancel()
    if watchdog.fired:
        resp.close()
        raise FetchError("timeout", "Request timed out")
    return resp


def _stream_hops(url, extra, max_redirects, ssl_context, remaining, watchdog, idle_timeout) -> StreamResponse:
    current = url
    for hop in range(max_redirects + 1):
        text, host, port, target = _check_url(current, STREAM_SCHEMES)
        scheme = urlsplit(text).scheme.lower()
        ips = resolve_public_all(host, port, remaining())
        head = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {_host_header(host, port, 443 if scheme == 'https' else 80)}\r\n"
            + "".join(extra)
            + "Accept-Encoding: identity\r\n"
            + "Connection: close\r\n\r\n"
        ).encode("ascii")
        sock = _open_stream_conn(scheme, host, port, ips, remaining, ssl_context, watchdog)
        keep = False
        try:
            try:
                sock.settimeout(remaining())
                sock.sendall(head)
            except socket.timeout:
                raise FetchError("timeout", "Request timed out") from None
            except (OSError, ssl.SSLError) as err:
                raise FetchError("network", f"Send failed: {err}") from None
            reader = _Reader(sock, remaining, raw_cap=2 * MAX_HEADER_BYTES)
            status, headers = _read_head(reader, allow_icy=True)
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location", "").strip()
                if not location:
                    raise FetchError("protocol", "Redirect without Location")
                if hop == max_redirects:
                    raise FetchError("too_many_redirects", "Too many redirects")
                if not _URL_SAFE_RE.fullmatch(location) or len(location) > MAX_URL_CHARS:
                    raise FetchError("invalid_url", "Malformed redirect")
                try:
                    current = urljoin(text, location)
                except ValueError:
                    raise FetchError("invalid_url", "Malformed redirect") from None
                continue
            if status not in (200, 206, 416):
                raise FetchError("http_status", f"HTTP {status}", status=status)
            ce = headers.get("content-encoding", "").strip().lower()
            if ce not in ("", "identity"):
                raise FetchError("protocol", f"Unexpected Content-Encoding {ce!r}")
            te = headers.get("transfer-encoding", "").strip().lower()
            if te and te != "chunked":
                raise FetchError("protocol", f"Unsupported Transfer-Encoding {te!r}")
            raw_len = headers.get("content-length")
            if not te and raw_len is not None and not re.fullmatch(r"\d{1,15}", raw_len):
                raise FetchError("protocol", "Malformed Content-Length")
            # headers are in: from now on only the per-read idle timeout applies, no size cap
            watchdog.unwatch(sock)
            idle = max(0.5, float(idle_timeout))
            reader.remaining = lambda: idle
            reader.raw_cap = 1 << 62
            keep = True
            return StreamResponse(text, status, headers, sock, reader)
        finally:
            if not keep:
                watchdog.unwatch(sock)
                try:
                    sock.close()
                except OSError:
                    pass
    raise FetchError("too_many_redirects", "Too many redirects")
