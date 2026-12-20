"""Hostile-input tests for the per-play stream relay (radio/relay.py), net.open_stream and the
player's relay wiring. Fake DNS and fake upstream servers on loopback only; never real stations.

The fake resolver maps test host names to addresses; connections to the "public" fake addresses are
diverted to a local fake upstream server, so the real address policy runs unchanged. A canary server
counts every connection that would reach a private address: it must stay at zero.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import mpv_player, net, relay  # noqa: E402
from radio.station import RadioStation  # noqa: E402

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP2 = "93.184.216.35"


class FakeUpstream:
    """A tiny HTTP server on loopback with per-path handlers ``fn(sock, request_bytes)``."""

    def __init__(self) -> None:
        self.routes: dict[str, callable] = {}
        self.requests: list[bytes] = []
        self.connections = 0
        self.sent_bytes = 0
        self.closed = threading.Event()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(32)
        self.port = self.srv.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            self.requests.append(req)
            path = req.split(b" ", 2)[1].decode()
            handler = self.routes.get(path)
            if handler is None:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            else:
                handler(conn, req)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self.closed.set()

    def close(self) -> None:
        self._stop = True
        try:
            self.srv.close()
        except OSError:
            pass


def reply(status: str, headers: dict[str, str] | list[tuple[str, str]], body: bytes = b"", *, raw_head: bytes = b""):
    items = headers.items() if isinstance(headers, dict) else headers

    def handler(conn, _req):
        head = f"{status}\r\n".encode() + b"".join(f"{k}: {v}\r\n".encode("latin-1") for k, v in items)
        conn.sendall(head + raw_head + b"\r\n" + body)
    return handler


MP3ISH = bytes([0xFF, 0xFB, 0x90, 0x64]) + bytes(range(256)) * 8  # binary, never "text"


class Net:
    """Fake DNS + connection diversion for net.open_stream; records every address it was asked to dial."""

    def __init__(self, upstream: FakeUpstream, answers: dict[str, list]):
        self.upstream = upstream
        self.answers = answers
        self.lookups: dict[str, int] = {}
        self.dialed: list[str] = []
        self._patches = [
            mock.patch.object(net, "_resolve", self._resolve),
            mock.patch.object(net, "_connect_any", self._connect_any),
        ]

    def _resolve(self, host, port, timeout):
        n = self.lookups.get(host, 0)
        self.lookups[host] = n + 1
        spec = self.answers.get(host)
        if spec is None:
            raise net.FetchError("network", f"no such host {host}")
        ips = spec[min(n, len(spec) - 1)] if isinstance(spec[0], list) else spec
        out = []
        for ip in ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((fam, socket.SOCK_STREAM, 6, "", (ip, port) if fam == socket.AF_INET else (ip, port, 0, 0)))
        return out

    def _connect_any(self, ips, port, remaining):
        self.dialed.extend(ips)
        for ip in ips:
            if ip not in (PUBLIC_IP, PUBLIC_IP2):
                raise AssertionError(f"policy let a connection to {ip} through")
        return socket.create_connection(("127.0.0.1", self.upstream.port), timeout=remaining())

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


def http_get(port: int, target: str, *, method="GET", headers: dict[str, str] | None = None,
             timeout: float = 10.0, read_body: bool = True, raw: bytes | None = None):
    """(status, header_lines, body) of one request to the relay."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        if raw is None:
            lines = [f"{method} {target} HTTP/1.1", f"Host: 127.0.0.1:{port}"]
            lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
            raw = ("\r\n".join(lines) + "\r\n\r\n").encode()
        s.sendall(raw)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        while read_body:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            body += chunk
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ")[1]) if lines and lines[0] else 0
        if header(lines[1:], "Transfer-Encoding") == "chunked" and read_body:
            body = dechunk(body)
        return status, lines[1:], body
    finally:
        s.close()


def dechunk(data: bytes) -> bytes:
    """The payload of a chunked body; a missing 0-chunk (dropped stream) keeps what arrived."""
    out = b""
    while data:
        size_line, sep, rest = data.partition(b"\r\n")
        if not sep:
            break
        size = int(size_line, 16)
        if size == 0:
            break
        out += rest[:size]
        data = rest[size + 2:]
    return out


def header(lines: list[str], name: str) -> str | None:
    for ln in lines:
        k, _, v = ln.partition(":")
        if k.strip().lower() == name.lower():
            return v.strip()
    return None


class RelayCase(unittest.TestCase):
    ANSWERS = {
        "radio.example": [PUBLIC_IP],
        "cdn.example": [PUBLIC_IP2],
        "evil.example": ["10.0.0.5"],
        "meta.example": ["169.254.169.254"],
        "ula.example": ["fd00::1"],
        "mapped.example": ["::ffff:127.0.0.1"],
        "mixed.example": [PUBLIC_IP, "192.168.1.1"],
        "rebind.example": [[PUBLIC_IP], ["127.0.0.1"]],
    }

    def setUp(self):
        self.up = FakeUpstream()
        self.addCleanup(self.up.close)
        self.canary = FakeUpstream()
        self.addCleanup(self.canary.close)
        self.net = Net(self.up, dict(self.ANSWERS))
        self.net.__enter__()
        self.addCleanup(self.net.__exit__)
        self.errors: list[str] = []
        self.relays: list[relay.StreamRelay] = []

    def tearDown(self):
        for r in self.relays:
            r.stop()
        self.assertEqual(self.canary.connections, 0, "a private address was contacted")

    def url(self, path: str, host: str = "radio.example") -> str:
        return f"http://{host}:{self.up.port}{path}"

    def start(self, upstream_url: str, **kw) -> tuple[relay.StreamRelay, str]:
        opener = kw.pop("opener", functools.partial(net.open_stream, head_timeout=3.0, idle_timeout=1.5))
        r = relay.StreamRelay(upstream_url, on_error=self.errors.append, opener=opener)
        entry = r.start()
        self.relays.append(r)
        return r, entry

    @staticmethod
    def target(url: str) -> str:
        return "/" + url.split("/", 3)[3]


class OpenStreamPolicyTests(RelayCase):
    def _blocked(self, location: str) -> None:
        self.up.routes["/r"] = reply("HTTP/1.1 302 Found", {"Location": location, "Content-Length": "0"})
        with self.assertRaises(net.FetchError) as ctx:
            net.open_stream(self.url("/r"), head_timeout=3)
        self.assertIn(ctx.exception.kind, ("blocked_host", "invalid_url"), location)

    def test_redirects_to_private_addresses_are_refused(self):
        cp = self.canary.port
        for loc in (f"http://127.0.0.1:{cp}/x", f"http://10.0.0.1:{cp}/x", f"http://169.254.169.254:{cp}/x",
                    f"http://[fd00::1]:{cp}/x", f"http://[::ffff:127.0.0.1]:{cp}/x", f"http://[::1]:{cp}/x",
                    f"http://localhost:{cp}/x", f"http://0x7f.1:{cp}/x", f"http://2130706433:{cp}/x",
                    f"http://evil.example:{cp}/x", f"http://meta.example:{cp}/x", f"http://ula.example:{cp}/x",
                    f"http://mapped.example:{cp}/x", f"http://mixed.example:{cp}/x",
                    "file:///etc/passwd", "ftp://radio.example/x", f"http://user:pw@radio.example:{cp}/"):
            self._blocked(loc)
        self.assertNotIn("10.0.0.5", self.net.dialed)

    def test_dns_rebinding_second_answer_private_is_refused(self):
        # first lookup public (pinned connection), the redirect's second lookup answers 127.0.0.1
        self.up.routes["/a"] = reply("HTTP/1.1 302 Found",
                                     {"Location": f"http://rebind.example:{self.up.port}/b", "Content-Length": "0"})
        with self.assertRaises(net.FetchError) as ctx:
            net.open_stream(self.url("/a", "rebind.example"), head_timeout=3)
        self.assertEqual(ctx.exception.kind, "blocked_host")
        self.assertEqual(self.net.lookups["rebind.example"], 2)
        self.assertEqual(self.net.dialed, [PUBLIC_IP])

    def test_public_redirect_is_followed_and_pinned(self):
        self.up.routes["/a"] = reply("HTTP/1.1 301 Moved", {"Location": f"https://cdn.example:{self.up.port}/b"})
        self.up.routes["/b"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        # https hop: the fake upstream speaks plain HTTP, so only check that the hop was pinned+validated
        with mock.patch.object(net, "_open_pinned", lambda host, port, ips, rem, ctx, wd: net._connect_any(ips, port, rem)):
            resp = net.open_stream(self.url("/a"), head_timeout=3)
        try:
            self.assertEqual(resp.url, f"https://cdn.example:{self.up.port}/b")
            self.assertEqual(resp.read_bounded(1 << 20), MP3ISH)
        finally:
            resp.close()
        self.assertEqual(self.net.dialed, [PUBLIC_IP, PUBLIC_IP2])

    def test_too_many_redirects(self):
        self.up.routes["/loop"] = reply("HTTP/1.1 302 Found", {"Location": "/loop"})
        with self.assertRaises(net.FetchError) as ctx:
            net.open_stream(self.url("/loop"), head_timeout=3)
        self.assertEqual(ctx.exception.kind, "too_many_redirects")
        self.assertEqual(len(self.up.requests), net.STREAM_MAX_REDIRECTS + 1)

    def test_only_allowlisted_request_headers_go_upstream(self):
        self.up.routes["/s"] = reply("HTTP/1.1 200 OK", {"Content-Length": "4"}, b"\xff\xfb\x90\x00")
        resp = net.open_stream(self.url("/s"), head_timeout=3, headers={
            "Range": "bytes=5-", "Icy-MetaData": "1", "Cookie": "secret", "X-Forwarded-For": "1.2.3.4",
            "Authorization": "Bearer x"})
        resp.close()
        req = self.up.requests[-1].decode("latin-1")
        self.assertIn("Range: bytes=5-\r\n", req)
        self.assertIn("Icy-MetaData: 1\r\n", req)
        self.assertIn(f"User-Agent: {net.USER_AGENT}\r\n", req)
        for bad in ("Cookie", "X-Forwarded-For", "Authorization"):
            self.assertNotIn(bad, req)

    def test_icy_status_line_and_chunked_body(self):
        self.up.routes["/icy"] = reply("ICY 200 OK", {"icy-metaint": "16"}, b"0123456789abcdef")
        resp = net.open_stream(self.url("/icy"), head_timeout=3)
        self.assertEqual((resp.status, resp.read_bounded(100)), (200, b"0123456789abcdef"))
        resp.close()
        self.up.routes["/c"] = reply("HTTP/1.1 200 OK", {"Transfer-Encoding": "chunked"}, b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
        resp = net.open_stream(self.url("/c"), head_timeout=3)
        self.assertEqual(resp.read_bounded(100), b"abcde")
        resp.close()

    def test_oversized_headers_refused(self):
        self.up.routes["/big"] = reply("HTTP/1.1 200 OK", {"X-Big": "a" * (70 * 1024)})
        with self.assertRaises(net.FetchError) as ctx:
            net.open_stream(self.url("/big"), head_timeout=3)
        self.assertEqual(ctx.exception.kind, "too_large")

    def test_slow_drip_head_ends_at_deadline(self):
        def drip(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\nX: ")
            for _ in range(100):
                conn.sendall(b"a")
                time.sleep(0.05)
        self.up.routes["/drip"] = drip
        start = time.monotonic()
        with self.assertRaises(net.FetchError) as ctx:
            net.open_stream(self.url("/drip"), head_timeout=1.0)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertLess(time.monotonic() - start, 2.5)

    def test_stalled_body_hits_idle_timeout(self):
        def stall(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n" + MP3ISH[:100])
            time.sleep(4)
        self.up.routes["/stall"] = stall
        resp = net.open_stream(self.url("/stall"), head_timeout=2, idle_timeout=0.8)
        try:
            self.assertEqual(resp.read(100), MP3ISH[:100])
            start = time.monotonic()
            with self.assertRaises(net.FetchError) as ctx:
                resp.read(100)
            self.assertEqual(ctx.exception.kind, "timeout")
            self.assertLess(time.monotonic() - start, 2.0)
        finally:
            resp.close()


class RelayAccessTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.up.routes["/live"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        self.r, self.entry = self.start(self.url("/live"))

    def test_entry_url_is_loopback_with_a_long_token(self):
        m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/r/1/([0-9a-f]{40})/stream", self.entry)
        self.assertIsNotNone(m, self.entry)
        self.assertEqual(int(m.group(1)), self.r.port)
        status, _, body = http_get(self.r.port, self.target(self.entry))
        self.assertEqual((status, body), (200, MP3ISH))

    def test_missing_or_wrong_token_is_404(self):
        good = self.target(self.entry)
        mac = good.split("/")[3]
        wrong = good.replace(mac, ("0" if mac[0] != "0" else "1") + mac[1:])
        for target in ("/", "/stream", "/r/1/stream", wrong, good.replace("/r/1/", "/r/2/"),
                       good + "x", good.replace("stream", "p.m3u8"), good + "?a=1", good.upper()):
            status, _, _ = http_get(self.r.port, target)
            self.assertEqual(status, 404, target)
        self.assertEqual(len(self.up.requests), 0)

    def test_other_methods_are_405(self):
        for method in ("POST", "PUT", "DELETE", "OPTIONS", "CONNECT", "TRACE"):
            target = "127.0.0.1:80" if method == "CONNECT" else self.target(self.entry)
            status, lines, _ = http_get(self.r.port, target, method=method)
            self.assertEqual(status, 405, method)
            self.assertEqual(header(lines, "Allow"), "GET, HEAD")
        self.assertEqual(len(self.up.requests), 0)

    def test_absolute_form_only_for_own_authority(self):
        good_abs = self.entry
        status, _, body = http_get(self.r.port, good_abs)
        self.assertEqual((status, body), (200, MP3ISH))
        for other in (good_abs.replace("127.0.0.1", "localhost"), f"http://10.0.0.1/{self.target(self.entry)}",
                      f"http://127.0.0.1:{self.canary.port}{self.target(self.entry)}",
                      f"http://127.0.0.1:{self.canary.port}/"):
            status, _, _ = http_get(self.r.port, other)
            self.assertEqual(status, 404, other)

    def test_malformed_and_oversized_requests(self):
        status, _, _ = http_get(self.r.port, "", raw=b"GARBAGE\r\n\r\n")
        self.assertEqual(status, 400)
        status, _, _ = http_get(self.r.port, "", raw=b"GET " + b"/a" * 5000 + b" HTTP/1.1\r\n\r\n")
        self.assertEqual(status, 400)

    def test_dripping_client_is_dropped_at_the_head_deadline(self):
        with mock.patch.object(relay, "REQUEST_HEAD_TIMEOUT", 1.0):
            s = socket.create_connection(("127.0.0.1", self.r.port), timeout=5)
            self.addCleanup(s.close)
            start = time.monotonic()
            got = b""
            try:
                for _ in range(60):
                    s.sendall(b"G")
                    time.sleep(0.05)
                    s.setblocking(False)
                    try:
                        got += s.recv(1024)
                    except BlockingIOError:
                        pass
                    finally:
                        s.setblocking(True)
                    if got:
                        break
            except OSError:
                pass
            self.assertLess(time.monotonic() - start, 2.5)
            self.assertTrue(got.startswith(b"HTTP/1.1 400") or got == b"", got)

    def test_head_request(self):
        status, lines, body = http_get(self.r.port, self.target(self.entry), method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(header(lines, "Content-Type"), "audio/mpeg")

    def test_stop_closes_listener(self):
        self.r.stop()
        time.sleep(0.1)
        with self.assertRaises(OSError):
            http_get(self.r.port, self.target(self.entry), timeout=1)


class RelayPolicyTests(RelayCase):
    def _play(self, path: str, host="radio.example", headers=None):
        r, entry = self.start(self.url(path, host))
        return r, http_get(r.port, self.target(entry), headers=headers)

    def test_redirect_to_private_hosts_refused_by_relay(self):
        cp = self.canary.port
        for i, loc in enumerate((f"http://127.0.0.1:{cp}/", f"http://10.1.2.3:{cp}/", f"http://169.254.169.254:{cp}/",
                                 f"http://[fc00::5]:{cp}/", f"http://[::ffff:127.0.0.1]:{cp}/",
                                 f"http://evil.example:{cp}/")):
            self.up.routes[f"/redir{i}"] = reply("HTTP/1.1 302 Found", {"Location": loc})
            self.errors.clear()
            _, (status, _, _) = self._play(f"/redir{i}")
            self.assertEqual(status, 502, loc)
            self.assertEqual(self.errors, ["blocked"], loc)

    def test_dns_rebinding_through_relay(self):
        self.up.routes["/a"] = reply("HTTP/1.1 302 Found", {"Location": "/b"})
        _, (status, _, _) = self._play("/a", host="rebind.example")
        self.assertEqual((status, self.errors), (502, ["blocked"]))
        self.assertEqual(self.net.dialed, [PUBLIC_IP])

    def test_entry_on_private_host_is_refused(self):
        _, (status, _, _) = self._play("/x", host="mixed.example")
        self.assertEqual((status, self.errors), (502, ["blocked"]))

    def test_pls_and_m3u_with_private_entries(self):
        cp = self.canary.port
        self.up.routes["/ok.mp3"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        pls = (f"[playlist]\nNumberOfEntries=5\nFile1=http://127.0.0.1:{cp}/a\nFile2=http://192.168.0.1:{cp}/b\n"
               f"File3=http://evil.example:{cp}/c\nFile4=http://[::1]:{cp}/d\nFile5=/ok.mp3\n")
        self.up.routes["/s.pls"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/x-scpls"}, pls.encode())
        _, (status, lines, body) = self._play("/s.pls")
        self.assertEqual((status, body), (200, MP3ISH))
        self.assertEqual(self.errors, [])
        m3u = f"#EXTM3U\n#EXTINF:-1,x\nhttp://10.0.0.1:{cp}/a\nhttp://mapped.example:{cp}/b\n"
        self.up.routes["/bad.m3u"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpegurl"}, m3u.encode())
        _, (status, _, _) = self._play("/bad.m3u")
        self.assertEqual((status, self.errors), (502, ["blocked"]))

    def test_playlist_in_disguise_is_never_passed_raw(self):
        # text sent as audio/mpeg: mpv would probe it as a playlist and follow the entry by itself
        cp = self.canary.port
        for i, body in enumerate((f"#EXTM3U\nhttp://127.0.0.1:{cp}/x\n", f"[playlist]\nFile1=http://10.0.0.1:{cp}/\n",
                                  f"http://127.0.0.1:{cp}/x\n", "ffconcat version 1.0\nfile 'x'\n",
                                  f"# mpv EDL v0\nhttp://127.0.0.1:{cp}/x\n", "<html>error</html>",
                                  f"FILE \"http://127.0.0.1:{cp}/a.mp3\" MP3\n", "﻿#EXTM3U\nx\n")):
            self.up.routes[f"/t{i}"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, body.encode())
            self.errors.clear()
            _, (status, _, out) = self._play(f"/t{i}")
            self.assertEqual(status, 502, body)
            self.assertEqual(out, b"")
            self.assertIn(self.errors[0], ("blocked", "unsupported", "no_entry"), body)

    def test_dash_refused(self):
        self.up.routes["/m.mpd"] = reply("HTTP/1.1 200 OK", {}, b"<MPD></MPD>")
        self.up.routes["/dash"] = reply("HTTP/1.1 200 OK", {"Content-Type": "application/dash+xml"}, b"\x00\x01")
        self.up.routes["/sniff"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"},
                                         b'<?xml version="1.0"?>\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"></MPD>')
        for path in ("/m.mpd", "/dash", "/sniff"):
            self.errors.clear()
            _, (status, _, _) = self._play(path)
            self.assertEqual((status, self.errors), (502, ["dash"]), path)

    def test_response_headers_are_allowlisted_and_cleaned(self):
        hostile = [("Content-Type", "audio/mpeg"), ("Set-Cookie", "a=b"), ("Location", "http://10.0.0.1/"),
                   ("icy-name", "Name\x01\x7f\x1b[31m" + "N" * 1000), ("icy-genre", "Rock\rInjected: yes"),
                   ("icy-metaint", "16000"), ("icy-br", "128"), ("icy-description", "D\x00e"),
                   ("icy-url", "http://10.0.0.1/"), ("X-Evil", "1"), ("Content-Length", str(len(MP3ISH)))]
        self.up.routes["/h"] = reply("HTTP/1.1 200 OK", hostile, MP3ISH)
        _, (status, lines, body) = self._play("/h", headers={"Icy-MetaData": "1"})
        self.assertEqual((status, body), (200, MP3ISH))
        names = {ln.split(":", 1)[0].lower() for ln in lines}
        self.assertEqual(names, {"content-type", "content-length", "icy-name", "icy-genre", "icy-metaint",
                                 "icy-br", "icy-description", "connection"})
        name = header(lines, "icy-name")
        self.assertLessEqual(len(name), relay.MAX_HEADER_VALUE)
        self.assertNotRegex(name, r"[\x00-\x1f\x7f]")
        self.assertEqual(header(lines, "icy-genre"), "RockInjected: yes")
        self.assertIsNone(header(lines, "Injected"))
        self.assertEqual(header(lines, "icy-metaint"), "16000")
        self.assertIn(b"Icy-MetaData: 1", self.up.requests[-1])

    def test_content_type_of_raw_body_is_never_a_playlist_type(self):
        self.up.routes["/x"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/x-mpegurl"}, MP3ISH)
        _, (status, _, _) = self._play("/x")
        self.assertEqual((status, self.errors), (502, ["unsupported"]))   # playlist type: parse or refuse
        self.up.routes["/y"] = reply("HTTP/1.1 200 OK", {"Content-Type": "text/plain"}, MP3ISH)
        self.errors.clear()
        _, (status, _, _) = self._play("/y")
        self.assertEqual((status, self.errors), (502, ["unsupported"]))
        self.up.routes["/z"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/aacp"}, MP3ISH)
        _, (status, lines, _) = self._play("/z")
        self.assertEqual((status, header(lines, "Content-Type")), (200, "audio/aacp"))

    def test_range_pass_through(self):
        def ranged(conn, req):
            m = re.search(rb"Range: bytes=(\d+)-", req)
            start = int(m.group(1)) if m else 0
            data = MP3ISH[start:]
            conn.sendall(f"HTTP/1.1 206 Partial Content\r\nContent-Type: audio/mpeg\r\nAccept-Ranges: bytes\r\n"
                         f"Content-Range: bytes {start}-{len(MP3ISH) - 1}/{len(MP3ISH)}\r\n"
                         f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        self.up.routes["/ep.mp3"] = ranged
        r, entry = self.start(self.url("/ep.mp3"))
        status, lines, body = http_get(r.port, self.target(entry), headers={"Range": "bytes=1000-"})
        self.assertEqual((status, body), (206, MP3ISH[1000:]))
        self.assertEqual(header(lines, "Content-Range"), f"bytes 1000-{len(MP3ISH) - 1}/{len(MP3ISH)}")
        self.assertEqual(header(lines, "Accept-Ranges"), "bytes")
        self.assertIn(b"Range: bytes=1000-\r\n", self.up.requests[-1])
        # a 206 that does not start where asked is refused
        self.up.routes["/liar.mp3"] = reply("HTTP/1.1 206 Partial Content", {"Content-Range": "bytes 0-9/10"}, b"#EXTM3U\nx\n")
        r, entry = self.start(self.url("/liar.mp3"))
        status, _, _ = http_get(r.port, self.target(entry), headers={"Range": "bytes=5-"})
        self.assertEqual(status, 502)

    def test_icy_metadata_bytes_pass_unchanged(self):
        meta = b"StreamTitle='Artist - Song';"
        meta += b"\x00" * (-len(meta) % 16)
        body = (MP3ISH[:1024] + bytes([len(meta) // 16]) + meta + MP3ISH[:1024] + b"\x00") * 4
        self.up.routes["/icy"] = reply("ICY 200 OK", {"icy-metaint": "1024", "Content-Type": "audio/mpeg"}, body)
        _, (status, lines, out) = self._play("/icy", headers={"Icy-MetaData": "1"})
        self.assertEqual((status, header(lines, "icy-metaint"), out), (200, "1024", body))

    def test_stalled_upstream_is_dropped(self):
        def stall(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n" + MP3ISH)
            time.sleep(5)
        self.up.routes["/stall"] = stall
        start = time.monotonic()
        _, (status, _, body) = self._play("/stall")
        self.assertEqual((status, body), (200, MP3ISH))
        self.assertLess(time.monotonic() - start, 4.0)

    def test_slow_drip_upstream_head(self):
        def drip(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\nX: ")
            for _ in range(200):
                conn.sendall(b"a")
                time.sleep(0.05)
        self.up.routes["/drip"] = drip
        start = time.monotonic()
        _, (status, _, _) = self._play("/drip")
        self.assertEqual(status, 502)
        self.assertLess(time.monotonic() - start, 5.0)

    def test_bounded_buffering_backpressure(self):
        sent = [0]
        stop = threading.Event()

        def endless(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n")
            chunk = MP3ISH * 8
            try:
                while not stop.is_set():
                    conn.sendall(chunk)
                    sent[0] += len(chunk)
            except OSError:
                pass
        self.up.routes["/endless"] = endless
        self.addCleanup(stop.set)
        r, entry = self.start(self.url("/endless"), opener=functools.partial(net.open_stream, head_timeout=3, idle_timeout=30))
        s = socket.create_connection(("127.0.0.1", r.port))
        self.addCleanup(s.close)
        s.sendall(f"GET {self.target(entry)} HTTP/1.1\r\n\r\n".encode())
        time.sleep(1.5)                      # the client does not read
        first = sent[0]
        time.sleep(1.5)
        self.assertEqual(sent[0], first, "relay kept reading upstream while mpv did not read")
        self.assertLess(first, 64 * 1024 * 1024)
        r.stop()
        stop.set()

    def test_stop_closes_both_sides_of_a_live_stream(self):
        stop = threading.Event()

        def endless(conn, _req):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n")
            try:
                while not stop.is_set():
                    conn.sendall(MP3ISH)
                    time.sleep(0.01)
            except OSError:
                pass
        self.up.routes["/live"] = endless
        self.addCleanup(stop.set)
        r, entry = self.start(self.url("/live"), opener=functools.partial(net.open_stream, head_timeout=3, idle_timeout=30))
        s = socket.create_connection(("127.0.0.1", r.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(f"GET {self.target(entry)} HTTP/1.1\r\n\r\n".encode())
        self.assertTrue(s.recv(1024))
        self.up.closed.clear()
        r.stop()
        deadline = time.monotonic() + 3
        eof = False
        while time.monotonic() < deadline:
            try:
                if not s.recv(65536):
                    eof = True
                    break
            except OSError:
                eof = True
                break
        self.assertTrue(eof, "relay connection still open after stop()")
        self.assertTrue(self.up.closed.wait(3), "upstream connection still open after stop()")


class HlsRewriteTests(RelayCase):
    URI_RE = re.compile(r'http://127\.0\.0\.1:\d+/r/\d+/[0-9a-f]{40}/[A-Za-z0-9._-]+')

    def _serve_hls(self, path: str, text: str, ctype="application/vnd.apple.mpegurl"):
        self.up.routes[path] = reply("HTTP/1.1 200 OK", {"Content-Type": ctype}, text.encode())

    def _assert_only_relay_uris(self, text: str) -> list[str]:
        uris = re.findall(r'URI="([^"]*)"', text) + [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
        for u in uris:
            self.assertRegex(u, self.URI_RE)
        self.assertNotIn("example", text)
        return uris

    def test_every_uri_is_rewritten_and_served_through_the_relay(self):
        p = self.up.port
        master = (
            "#EXTM3U\n# a comment http://10.0.0.1/\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="http://cdn.example:{p}/alt.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=64000,AUDIO="a"\nmedia.m3u8\n'
            f'#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=1,URI="/iframe.m3u8"\n'
        )
        media = (
            "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:7\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x00000000000000000000000000000001\n'
            '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4.0,title with http://10.0.0.1/ text\nseg7.ts\n'
            f"#EXTINF:4.0,\nhttp://cdn.example:{p}/abs/seg8.aac\n#EXT-X-ENDLIST\n"
        )
        self._serve_hls("/live/master.m3u8", master)
        self._serve_hls("/live/media.m3u8", media, ctype="audio/mpegurl")
        self.up.routes["/live/seg7.ts"] = reply("HTTP/1.1 200 OK", {"Content-Type": "video/mp2t"}, b"\x47" + MP3ISH)
        self.up.routes["/live/key.bin"] = reply("HTTP/1.1 200 OK", {}, b"K" * 16)
        r, entry = self.start(self.url("/live/master.m3u8"))
        status, lines, body = http_get(r.port, self.target(entry))
        self.assertEqual((status, header(lines, "Content-Type")), (200, "application/vnd.apple.mpegurl"))
        text = body.decode()
        uris = self._assert_only_relay_uris(text)
        self.assertEqual(len(uris), 3)
        self.assertNotIn("comment", text)
        variant = [u for u in uris if u.endswith("p.m3u8")]
        status, _, body = http_get(r.port, self.target(text.splitlines()[3]))
        self.assertEqual(status, 200)
        media_out = body.decode()
        muris = self._assert_only_relay_uris(media_out)
        self.assertEqual(len(muris), 4)
        self.assertNotIn("title with", media_out)          # EXTINF titles are dropped, lines rebuilt
        seg = [u for u in muris if u.endswith("/s.ts")][0]
        self.assertTrue([u for u in muris if u.endswith("/s.aac")])
        self.assertTrue([u for u in muris if u.endswith("/s.mp4")])
        status, _, body = http_get(r.port, self.target(seg))
        self.assertEqual((status, body), (200, b"\x47" + MP3ISH))
        key = [u for u in muris if u.endswith("/k")][0]
        status, _, body = http_get(r.port, self.target(key))
        self.assertEqual((status, body), (200, b"K" * 16))
        self.assertTrue(variant)
        self.assertEqual(self.errors, [])

    def _refused(self, text: str, code: str, fetch_children: bool = False):
        self.errors.clear()
        self._serve_hls("/h.m3u8", text)
        r, entry = self.start(self.url("/h.m3u8"))
        status, _, body = http_get(r.port, self.target(entry))
        if fetch_children:
            self.assertEqual(status, 200)
            for line in body.decode().splitlines():
                for u in re.findall(r'URI="([^"]*)"', line) or ([line] if line and not line.startswith("#") else []):
                    http_get(r.port, self.target(u))
        else:
            self.assertEqual(status, 502)
        self.assertEqual(self.errors[:1], [code])

    def test_private_segment_key_variant_are_refused(self):
        cp = self.canary.port
        hdr = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
        self._refused(hdr + f"#EXTINF:4,\nhttp://127.0.0.1:{cp}/seg.ts\n", "blocked")
        self._refused(hdr + f"#EXTINF:4,\nhttp://[fd12::1]:{cp}/seg.ts\n", "blocked")
        self._refused(hdr + f'#EXT-X-KEY:METHOD=AES-128,URI="http://10.0.0.1:{cp}/k"\n#EXTINF:4,\ns.ts\n', "blocked")
        self._refused(f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttp://169.254.169.254:{cp}/v.m3u8\n", "blocked")
        self._refused(f'#EXTM3U\n#EXT-X-MAP:URI="http://[::ffff:127.0.0.1]:{cp}/i.mp4"\n', "blocked")
        # names that resolve privately pass the syntax check but are refused when fetched
        self._refused(hdr + f"#EXTINF:4,\nhttp://evil.example:{cp}/seg.ts\n", "blocked", fetch_children=True)
        self._refused(hdr + f'#EXT-X-KEY:METHOD=AES-128,URI="http://ula.example:{cp}/k"\n', "blocked",
                      fetch_children=True)
        self._refused(f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttp://rebind.example:{self.up.port}/v.m3u8\n"
                      .replace("rebind.example", "meta.example"), "blocked", fetch_children=True)

    def test_unknown_uri_tags_and_odd_uris_are_refused(self):
        cp = self.canary.port
        hdr = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
        self._refused(hdr + f'#EXT-X-FUTURE-THING:URI="http://127.0.0.1:{cp}/x"\n', "unsupported")
        self._refused(hdr + f"#EXT-X-SOMETHING:http://127.0.0.1:{cp}/x\n", "unsupported")
        self._refused(hdr + f"#EXT-X-KEY:METHOD=AES-128,URI=http://127.0.0.1:{cp}/k\n", "unsupported")
        self._refused(hdr + '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n', "blocked")
        self._refused(hdr + "#EXTINF:4,\nfile:///etc/passwd\n", "blocked")
        self._refused(hdr + "#EXT-X-VERSION:3 URI\n", "unsupported")

    def test_segment_that_is_text_is_refused(self):
        cp = self.canary.port
        self._serve_hls("/h.m3u8", "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg.ts\n")
        self.up.routes["/seg.ts"] = reply("HTTP/1.1 200 OK", {"Content-Type": "video/mp2t"},
                                          f"#EXTM3U\n#EXT-X-TARGETDURATION:4\nhttp://127.0.0.1:{cp}/\n".encode())
        r, entry = self.start(self.url("/h.m3u8"))
        _, _, body = http_get(r.port, self.target(entry))
        seg = body.decode().strip().splitlines()[-1]
        status, _, out = http_get(r.port, self.target(seg))
        self.assertEqual((status, out, self.errors), (502, b"", ["unsupported"]))

    def test_route_table_is_bounded(self):
        with mock.patch.object(relay, "MAX_ROUTES", 50):
            r, _ = self.start(self.url("/x"))
            for i in range(200):
                r._register(f"http://radio.example/seg{i}.ts", "segment", "ts")
            self.assertLessEqual(len(r._routes), 50)
            self.assertLessEqual(len(r._route_ids), 50)


class TextSniffTests(unittest.TestCase):
    def test_audio_signatures_are_binary(self):
        for prefix in (b"ID3\x04\x00\x00\x00\x00\x00\x23" + bytes(range(200)), b"OggS\x00\x02" + bytes(500),
                       b"fLaC\x00\x00\x00\x22" + bytes(100), b"\x47\x40\x11\x10" + bytes(184), MP3ISH[:512],
                       b"\xff\xf1\x50\x80" + bytes(300), b"RIFF\x24\x08\x00\x00WAVE"):
            self.assertFalse(relay.looks_like_text(prefix), prefix[:8])

    def test_text_forms(self):
        for prefix in (b"#EXTM3U\n", b"\xef\xbb\xbf[playlist]", "﻿#EXTM3U".encode("utf-16-le").replace(b"", b"")
                       if False else b"\xff\xfe#\x00E\x00X\x00T\x00", b"http://x/\n", "Grüße\n".encode() + b"\xc3"):
            self.assertTrue(relay.looks_like_text(prefix), prefix)


class _FakeProc:
    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class _FakeSock:
    def __init__(self):
        self.sent: list[list] = []

    def sendall(self, payload):
        self.sent.append(json.loads(payload)["command"])

    def close(self):
        pass


def _station(url: str, uuid: str = "00000000-0000-0000-0000-0000000000a1") -> RadioStation:
    return RadioStation.from_api_dict({"stationuuid": uuid, "name": "S", "url_resolved": url,
                                       "geo_lat": 1.0, "geo_long": 2.0})


class PlayerRelayTests(unittest.TestCase):
    def _player(self):
        player = mpv_player.MpvPlayer()
        self.addCleanup(player.dispose)
        self.sock = _FakeSock()
        self.spawned: list[tuple] = []

        def spawn(vol, muted, sock_path, proxy_url="x"):
            self.spawned.append((vol, muted, sock_path, proxy_url))
            return _FakeProc(), self.sock, ""
        patches = [mock.patch.object(mpv_player, "stream_host_check", return_value=True),
                   mock.patch.object(player, "_spawn_and_connect_mpv", side_effect=spawn),
                   mock.patch.object(player, "_ipc_reader", lambda *a: None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return player

    def _wait(self, cond, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_mpv_only_ever_loads_the_relay(self):
        player = self._player()
        player.play(_station("https://stream.example/live.mp3"))
        self.assertTrue(self._wait(lambda: any(c[0] == "loadfile" for c in self.sock.sent)))
        loads = [c for c in self.sock.sent if c[0] == "loadfile"]
        relay_obj = player._relay
        self.assertEqual(loads, [["loadfile", relay_obj.entry_url, "replace"]])
        self.assertRegex(loads[0][1], r"^http://127\.0\.0\.1:\d+/r/1/[0-9a-f]{40}/stream$")
        self.assertIn(["set_property", "options/http-proxy", relay_obj.proxy_url], self.sock.sent)
        self.assertEqual(self.spawned[0][3], relay_obj.proxy_url)
        for cmd in self.sock.sent:
            self.assertNotIn("stream.example", json.dumps(cmd))

    def test_relay_stopped_on_stop_next_pause_and_quit(self):
        player = self._player()
        player.play(_station("https://stream.example/a.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        first = player._relay
        player.play(_station("https://stream.example/b.mp3", "00000000-0000-0000-0000-0000000000b2"))
        self.assertTrue(first.stopped)                    # next station
        self.assertTrue(self._wait(lambda: player._relay is not None and player._relay is not first))
        second = player._relay
        player.stop()
        self.assertTrue(second.stopped)
        self.assertIsNone(player._relay)
        player.play(_station("https://stream.example/c.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        third = player._relay
        player.pause()                                    # live pause = stop
        self.assertTrue(third.stopped)
        player.play(_station("https://stream.example/d.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        fourth = player._relay
        player.dispose()
        self.assertTrue(fourth.stopped)

    def test_relay_refusal_shows_translated_error_and_stops(self):
        player = self._player()
        player.play(_station("https://stream.example/a.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        r = player._relay
        r._on_error("dash")
        snap = player.snapshot()
        self.assertEqual((snap.status, snap.error_message), ("error", "DASH streams are not supported"))
        self.assertTrue(r.stopped)
        for code, msg in mpv_player.RELAY_ERRORS.items():
            for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
                cat = json.loads((Path(__file__).resolve().parents[1] / "translations" / f"{lang}.json").read_text())
                self.assertTrue(cat.get(msg), (lang, msg))
        self.assertIn(["stop"], self.sock.sent)

    def test_relay_start_failure_is_an_error_not_a_crash(self):
        player = self._player()

        class Broken(relay.StreamRelay):
            def start(self):
                raise OSError("no ports")
        player._relay_factory = Broken
        player.play(_station("https://stream.example/a.mp3"))
        self.assertTrue(self._wait(lambda: player.snapshot().status == "error"))
        self.assertEqual(player.snapshot().error_message, mpv_player.RELAY_START_ERROR)
        self.assertEqual(self.spawned, [])

    def test_mpv_argv_has_no_remote_url_and_locks_mpv_to_the_relay(self):
        argv = mpv_player.MpvPlayer.mpv_command("/usr/bin/mpv", 50, False, Path("/run/x.sock"),
                                                "http://127.0.0.1:4321/")
        for arg in argv:
            for url in re.findall(r"[a-z]+://[^\s,]*", arg):
                self.assertTrue(url.startswith("http://127.0.0.1:4321/"), arg)
        for opt in ("--ytdl=no", "--load-unsafe-playlists=no", "--load-scripts=no", "--no-config",
                    "--curl-enabled=no", "--curl-max-redirects=0",
                    "--http-proxy=http://127.0.0.1:4321/",
                    "--demuxer=lavf",
                    "--demuxer-lavf-o=max_redirects=0,protocol_whitelist=[http,tcp,crypto],format_whitelist=[aac,ac3,"
                    "aiff,asf,caf,eac3,flac,hls,loas,matroska,mov,mp3,mpegts,ogg,wav,wv]"):
            self.assertIn(opt, argv)
        lavf = [a for a in argv if a.startswith("--stream-lavf-o=")][0]
        self.assertTrue(lavf.endswith(",max_redirects=0,protocol_whitelist=[http,tcp,crypto]"))
        with mock.patch.dict("os.environ", {"http_proxy": "http://10.0.0.1:3128", "NO_PROXY": "*",
                                            "HTTPS_PROXY": "x", "ALL_PROXY": "y"}):
            env = mpv_player.MpvPlayer.mpv_env()
        self.assertFalse({k for k in env if k.lower().endswith("_proxy")})
        old = mpv_player.MpvPlayer.mpv_command("/usr/bin/mpv", 50, False, Path("/run/x.sock"),
                                               "http://127.0.0.1:4321/", curl=False)
        self.assertFalse([a for a in old if a.startswith("--curl")])  # an older mpv would refuse them

    @unittest.skipUnless(shutil.which("mpv"), "mpv not installed")
    def test_curl_backend_detection_matches_installed_mpv(self):
        mpv_player._curl_support.clear()
        has = mpv_player.mpv_has_curl_options(shutil.which("mpv"))
        out = subprocess.run([shutil.which("mpv"), "--no-config", "--list-options"], capture_output=True,
                             timeout=10).stdout.decode()
        self.assertEqual(has, " --curl-enabled " in out)
        self.assertTrue(mpv_player.mpv_has_curl_options("/nonexistent/mpv"))


class RoundOneHardeningTests(RelayCase):
    """agy round 1: disguised manifests, HLS attribute smuggling, dripping bounded reads, lifecycle."""

    def _entry(self, path, body, ctype="audio/mpeg", headers=None):
        self.up.routes[path] = reply("HTTP/1.1 200 OK", {"Content-Type": ctype, **(headers or {})}, body)
        self.errors.clear()
        r, entry = self.start(self.url(path))
        return r, http_get(r.port, self.target(entry))

    def test_disguised_manifests_never_pass_raw(self):
        cp = self.canary.port
        hls = f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nhttp://127.0.0.1:{cp}/a.ts\n".encode()
        dash = f'<?xml version="1.0"?><!-- \x01 --><MPD><BaseURL>http://127.0.0.1:{cp}/</BaseURL></MPD>'.encode()
        id3 = b"ID3\x04\x00\x00\x00\x00\x00\x00"
        big_id3 = b"ID3\x04\x00\x00\x00\x00\x10\x00" + b"\x00" * 2048   # 2048-byte tag
        bodies = {
            "/ctl": b"#EXTM3U\n# \x01\x1b\x7f\n" + hls[8:],          # control bytes
            "/latin": "#EXTM3U\n#EXTINF:-1,Caf\xe9\n".encode("latin-1") + f"http://10.0.0.1:{cp}/\n".encode(),
            "/id3hls": id3 + hls,
            "/bigid3": big_id3 + hls,
            "/id3dash": id3 + dash,
            "/dash": dash,
            "/utf16": "#EXTM3U\nhttp://127.0.0.1/\n".encode("utf-16-le"),
            "/ws": b"\r\n  \t" + hls,
            "/asx": f'<asx version="3"><entry><ref href="http://127.0.0.1:{cp}/"/></entry></asx>'.encode(),
        }
        for path, body in bodies.items():
            _, (status, _, out) = self._entry(path, body)
            self.assertEqual(status, 502, path)
            self.assertEqual(out, b"", path)
            self.assertTrue(self.errors and self.errors[0] in ("unsupported", "blocked", "dash"), (path, self.errors))

    def test_live_stream_starting_mid_frame_on_any_byte_still_plays(self):
        for first in (b"#", b"[", b"<", b" ", b"\n", b"h"):
            body = first + MP3ISH
            _, (status, _, out) = self._entry(f"/mid{first.hex()}", body)
            self.assertEqual((status, out), (200, body), first)

    def test_stacked_id3_tags_are_refused_quickly(self):
        cp = self.canary.port
        tiny = b"ID3\x04\x00\x00\x00\x00\x00\x06" + b"\x00" * 6           # a 16-byte tag
        body = b"ID3\x04\x00\x00\x00\x00\x00\x02\x00\x00" + tiny * 131072
        start = time.monotonic()
        _, (status, _, out) = self._entry("/stacked", body)
        self.assertEqual((status, out, self.errors), (502, b"", ["unsupported"]))
        self.assertLess(time.monotonic() - start, 2.0)
        # an invalid ID3 header (version 0xFF) is not skipped, as FFmpeg does not skip it either
        fake = b"ID3\xff\xff\x00\x7f\x7f\x7f\x7f" + f"#EXTM3U\nhttp://127.0.0.1:{cp}/\n".encode()
        _, (status, _, out) = self._entry("/fakeid3", fake)
        self.assertEqual((status, out), (200, fake))   # binary start: raw, and FFmpeg sees "ID3\xff" at 0

    def test_icy_interleaving_cannot_hide_a_manifest(self):
        # FFmpeg removes ICY blocks before probing: the relay must sniff the same de-interleaved bytes
        cp = self.canary.port
        hls = f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nhttp://127.0.0.1:{cp}/a.ts\n".encode()
        block = bytes([1]) + b"StreamTitle='';\x00"                 # one 16-byte metadata block
        # 1) a playlist with a block after every 1024 media bytes
        media = hls + b"\n" * 4096
        raw = media[:1024] + block + media[1024:2048] + block + media[2048:]
        self.up.routes["/icyhls"] = reply("ICY 200 OK", {"icy-metaint": "1024", "Content-Type": "audio/mpeg"}, raw)
        _, (status, _, out) = self._play_with("/icyhls", {"Icy-MetaData": "1"})
        self.assertEqual((status, out), (502, b""))
        # 2) an ID3 tag that fills the first interval exactly, the manifest right after the block
        tag = b"ID3\x04\x00\x00\x00\x00\x07\x76" + b"\x00" * 1014           # 10 + 1014 = 1024 bytes
        media = tag + hls + b"\n" * 4096
        raw = media[:1024] + block + media[1024:2048] + block + media[2048:]
        self.assertFalse(relay.looks_like_text(raw[1024:1536]) or relay.has_manifest_marker(raw[1024:1536]))
        self.up.routes["/icyid3"] = reply("ICY 200 OK", {"icy-metaint": "1024", "Content-Type": "audio/mpeg"}, raw)
        _, (status, _, out) = self._play_with("/icyid3", {"Icy-MetaData": "1"})
        self.assertEqual((status, out), (502, b""))

    def _play_with(self, path, headers):
        self.errors.clear()
        r, entry = self.start(self.url(path))
        return r, http_get(r.port, self.target(entry), headers=headers)

    def test_icy_interval_must_be_asked_for_and_sane(self):
        self.up.routes["/unasked"] = reply("ICY 200 OK", {"icy-metaint": "16000"}, MP3ISH)
        _, (status, _, _) = self._play_with("/unasked", {})
        self.assertEqual((status, self.errors), (502, ["unsupported"]))
        for bad in ("4", "1023", "1000001", "abc", "0"):
            self.up.routes["/tiny"] = reply("ICY 200 OK", {"icy-metaint": bad}, MP3ISH)
            _, (status, _, _) = self._play_with("/tiny", {"Icy-MetaData": "1"})
            self.assertEqual(status, 502, bad)

    def test_hls_segments_never_ask_for_icy_and_long_lines_are_refused(self):
        self.up.routes["/h.m3u8"] = reply("HTTP/1.1 200 OK", {"Content-Type": "application/vnd.apple.mpegurl"},
                                          b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg.ts\n")
        self.up.routes["/seg.ts"] = reply("HTTP/1.1 200 OK", {"Content-Type": "video/mp2t"}, b"\x47" + MP3ISH)
        r, entry = self.start(self.url("/h.m3u8"))
        _, _, body = http_get(r.port, self.target(entry), headers={"Icy-MetaData": "1"})
        seg = body.decode().strip().splitlines()[-1]
        status, _, _ = http_get(r.port, self.target(seg), headers={"Icy-MetaData": "1"})
        self.assertEqual(status, 200)
        self.assertNotIn(b"Icy-MetaData", self.up.requests[-1])
        long_name = "A" * 1000
        text = ("#EXTM3U\n#EXT-X-TARGETDURATION:4\n" + ",".join([f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="{long_name}"']
                + [f'X-N{i}="{long_name}"' for i in range(4)]) + ',URI="a.m3u8"\n')
        self.up.routes["/long.m3u8"] = reply("HTTP/1.1 200 OK", {"Content-Type": "application/vnd.apple.mpegurl"},
                                             text.encode())
        _, (status, _, _) = self._play_with("/long.m3u8", {})
        self.assertEqual((status, self.errors), (502, ["unsupported"]))

    def test_icy_stripper_matches_ffmpeg_framing(self):
        media = bytes(range(256)) * 20
        raw = bytearray()
        for i in range(0, len(media), 1024):
            raw += media[i:i + 1024]
            if len(media[i:i + 1024]) == 1024:
                raw += bytes([2]) + b"x" * 32
        st = relay.IcyStripper(1024)
        out = b"".join(st.feed(bytes(raw[j:j + 7])) for j in range(0, len(raw), 7))
        self.assertEqual(out, media)

    def test_id3_tagged_audio_still_plays(self):
        audio = b"ID3\x04\x00\x00\x00\x00\x01\x00" + b"\x00" * 128 + MP3ISH
        _, (status, _, out) = self._entry("/tagged.mp3", audio)
        self.assertEqual((status, out), (200, audio))

    def _hls_refused(self, line: str):
        cp = self.canary.port
        text = f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n{line.replace('CANARY', f'http://127.0.0.1:{cp}/x')}\n#EXTINF:4,\ns.ts\n"
        _, (status, _, body) = self._entry("/h.m3u8", text.encode(), ctype="application/vnd.apple.mpegurl")
        self.assertEqual(status, 502, line)
        self.assertNotIn(str(cp).encode(), body)
        self.assertTrue(self.errors and self.errors[0] in ("unsupported", "blocked"), (line, self.errors))

    def test_hls_attribute_smuggling_is_refused(self):
        for line in ('#EXT-X-KEY:METHOD=AES-128,URI="CANARY',                 # unclosed quote
                     '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="URI=",URI="CANARY"',  # quote desync
                     '#EXT-X-KEY:METHOD=AES-128,uri="CANARY"',                # lower-case name
                     '#EXT-X-KEY:METHOD=AES-128,URI = "CANARY"',              # spaces
                     '#EXT-X-KEY:METHOD=AES-128,URI="k1",URI="CANARY"',       # duplicate
                     '#EXT-X-KEY:METHOD=AES-128,URI=CANARY',                  # unquoted
                     '#EXT-X-MAP:URI="m.mp4",X-OTHER="CANARY"',              # URL in another attribute
                     '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",X-ASSET-URI="CANARY"',
                     '#EXT-X-STREAM-INF:BANDWIDTH=1,URI="CANARY"',            # URI where none belongs
                     '#EXT-X-KEY:METHOD=AES-128',                             # key without URI
                     '#EXT-X-TARGETDURATION:4,CANARY',                        # value tag with junk
                     '#EXT-X-KEY:METHOD=AES-128,URI="a\x01b"',
                     '#EXT-X-KEY:METHOD=AES-128,URI="CANARY",',               # trailing comma
                     # FFmpeg treats \" as an escaped quote: the X-A value would turn into a URI attribute
                     '#EXT-X-KEY:METHOD=AES-128,URI="k.bin",KEYFORMAT="\\",X-A="a=b,URI=//127.0.0.1:9/x,Z=1"',
                     '#EXT-X-MAP:URI="m.mp4",BYTERANGE="1@0",X-B="//evil.example/x"'):
            self._hls_refused(line)

    def test_rewritten_hls_is_rebuilt_from_checked_parts_only(self):
        text = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:1\n"
                "#EXT-X-PROGRAM-DATE-TIME:2026-12-02T01:00:00.000Z\n#EXT-X-FOO:bar\n# comment\n"
                '#EXT-X-SESSION-DATA:DATA-ID="x",URI="http://10.0.0.1/"\n'
                '#EXT-X-KEY:METHOD=NONE\n#EXTINF:4.5,Artist - "Song" http://x/\nseg.ts\n'
                "#EXTINF:4,\nnext.m3u8\n#EXT-X-ENDLIST\n")
        r, (status, _, body) = self._entry("/ok.m3u8", text.encode(), ctype="application/vnd.apple.mpegurl")
        self.assertEqual(status, 200)
        out = body.decode()
        self.assertEqual(out.splitlines()[:6], ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4",
                                                "#EXT-X-MEDIA-SEQUENCE:1",
                                                "#EXT-X-PROGRAM-DATE-TIME:2026-12-02T01:00:00.000Z",
                                                "#EXT-X-KEY:METHOD=NONE"])
        for bad in ("FOO", "comment", "SESSION-DATA", "Artist", "10.0.0.1", "example"):
            self.assertNotIn(bad, out)
        segs = [ln for ln in out.splitlines() if not ln.startswith("#")]
        self.assertTrue(segs[0].endswith("/s.ts"))
        self.assertTrue(segs[1].endswith("/s"), segs[1])   # a segment named .m3u8 gets no playlist extension

    def test_dripping_playlist_and_prefix_reads_end_at_their_deadline(self):
        def drip(head):
            def handler(conn, _req):
                conn.sendall(head)
                for _ in range(400):
                    conn.sendall(b"#")
                    time.sleep(0.02)
            return handler
        with mock.patch.object(relay, "BOUNDED_READ_TIMEOUT", 1.0):
            opener = functools.partial(net.open_stream, head_timeout=3.0, idle_timeout=5.0)
            for path, head in (("/drip.m3u8", b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\n\r\n#EXTM3U\n"),
                               ("/drip.mp3", b"HTTP/1.1 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n")):
                self.up.routes[path] = drip(head)
                r, entry = self.start(self.url(path), opener=opener)
                start = time.monotonic()
                status, _, _ = http_get(r.port, self.target(entry))
                self.assertEqual(status, 502, path)
                self.assertLess(time.monotonic() - start, 3.0, path)

    def test_resolved_playlist_entry_is_reused_for_seeks(self):
        def ranged(conn, req):
            m = re.search(rb"Range: bytes=(\d+)-", req)
            start = int(m.group(1)) if m else 0
            data = MP3ISH[start:]
            conn.sendall(f"HTTP/1.1 206 Partial Content\r\nContent-Type: audio/mpeg\r\n"
                         f"Content-Range: bytes {start}-{len(MP3ISH) - 1}/{len(MP3ISH)}\r\n"
                         f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        self.up.routes["/ep.mp3"] = ranged
        self.up.routes["/ep.m3u"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/x-mpegurl"}, b"/ep.mp3\n")
        r, entry = self.start(self.url("/ep.m3u"))
        status, _, body = http_get(r.port, self.target(entry), headers={"Range": "bytes=0-"})
        self.assertEqual((status, body), (206, MP3ISH))
        before = len(self.up.requests)
        status, lines, body = http_get(r.port, self.target(entry), headers={"Range": "bytes=500-"})
        self.assertEqual((status, body), (206, MP3ISH[500:]))
        later = [q.split(b"\r\n", 1)[0] for q in self.up.requests[before:]]
        self.assertEqual(later, [b"GET /ep.mp3 HTTP/1.1"])

    def test_seek_while_first_answer_still_streams_uses_resolved_entry(self):
        big = MP3ISH * 2000                                   # ~12 MB: the first answer blocks on backpressure

        def ranged(conn, req):
            m = re.search(rb"Range: bytes=(\d+)-", req)
            start = int(m.group(1)) if m else 0
            data = big[start:]
            try:
                conn.sendall(f"HTTP/1.1 206 Partial Content\r\nContent-Type: audio/mpeg\r\n"
                             f"Content-Range: bytes {start}-{len(big) - 1}/{len(big)}\r\n"
                             f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            except OSError:
                pass
        self.up.routes["/ep.mp3"] = ranged
        self.up.routes["/ep.pls"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/x-scpls"},
                                          b"[playlist]\nFile1=/ep.mp3\n")
        r, entry = self.start(self.url("/ep.pls"))
        first = socket.create_connection(("127.0.0.1", r.port), timeout=5)
        self.addCleanup(first.close)
        first.sendall(f"GET {self.target(entry)} HTTP/1.1\r\nRange: bytes=0-\r\n\r\n".encode())
        self.assertTrue(first.recv(4096))                     # streaming, not read further
        before = len(self.up.requests)
        s = socket.create_connection(("127.0.0.1", r.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(f"GET {self.target(entry)} HTTP/1.1\r\nRange: bytes=3000000-\r\n\r\n".encode())
        head = s.recv(4096)
        self.assertTrue(head.startswith(b"HTTP/1.1 206"), head[:40])
        self.assertIn(f"Content-Range: bytes 3000000-{len(big) - 1}/{len(big)}".encode(), head)
        later = [q.split(b"\r\n", 1)[0] for q in self.up.requests[before:]]
        self.assertEqual(later, [b"GET /ep.mp3 HTTP/1.1"])
        r.stop()

    def test_nested_playlists_share_one_attempt_budget(self):
        cp = self.canary.port
        inner = "".join(f"http://evil.example:{cp}/{i}\n" for i in range(20)).encode()
        for i in range(20):
            self.up.routes[f"/in{i}.m3u"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/x-mpegurl"}, inner)
        outer = "".join(f"/in{i}.m3u\n" for i in range(20)).encode()
        _, (status, _, _) = self._entry("/outer.m3u", outer, ctype="audio/x-mpegurl")
        self.assertEqual(status, 502)
        self.assertLessEqual(len(self.up.requests), 1 + relay.MAX_ENTRIES_TRIED)

    def test_entry_route_survives_route_eviction(self):
        with mock.patch.object(relay, "MAX_ROUTES", 10):
            self.up.routes["/live"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
            r, entry = self.start(self.url("/live"))
            for i in range(50):
                r._register(f"http://radio.example/seg{i}.ts", "segment", "ts")
            self.assertLessEqual(len(r._routes), 10)
            status, _, body = http_get(r.port, self.target(entry))
            self.assertEqual((status, body), (200, MP3ISH))


class PlayerLifecycleTests(PlayerRelayTests):
    def test_relay_dropped_when_an_episode_ends(self):
        player = self._player()
        player.play(_station("https://stream.example/ep.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        r = player._relay
        with player._lock:
            player._is_on_demand = True
            player._file_loaded = True
            player._duration_sec = 10.0
            player._position_sec = 9.9
        player._handle_ipc_line(b'{"event":"end-file","reason":"eof"}')
        self.assertTrue(r.stopped)
        self.assertIsNone(player._relay)
        self.assertEqual(player.snapshot().status, "stopped")

    def test_relay_dropped_when_a_paused_episode_ends(self):
        player = self._player()
        player.play(_station("https://stream.example/ep.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        r = player._relay
        with player._lock:
            player._want_playing = False
            player._status = "paused"
        player._handle_ipc_line(b'{"event":"end-file","reason":"eof"}')
        self.assertTrue(r.stopped)
        self.assertIsNone(player._relay)

    def test_late_report_of_a_replaced_relay_changes_nothing(self):
        player = self._player()
        player.play(_station("https://stream.example/a.mp3"))
        self.assertTrue(self._wait(lambda: player._relay is not None))
        old = player._relay
        with player._lock:
            player._schedule_reconnect_locked(player._generation)   # same generation, relay replaced
        self.assertTrue(old.stopped)
        old._reported = False
        old._stopped.clear()
        old._report("blocked")
        self.assertNotEqual(player.snapshot().status, "error")

    def test_old_files_end_while_next_station_is_checked_is_ignored(self):
        player = self._player()
        release = threading.Event()
        with mock.patch.object(mpv_player, "stream_host_check", side_effect=lambda u: release.wait(3) or True):
            player.play(_station("https://stream.example/b.mp3"))
            player._handle_ipc_line(b'{"event":"end-file","reason":"error"}')
            self.assertIsNone(player._reconnect_timer)
            release.set()
        self.assertTrue(self._wait(lambda: player._relay is not None))

    def test_argv_forces_lavf_and_a_demuxer_whitelist(self):
        argv = mpv_player.MpvPlayer.mpv_command("/usr/bin/mpv", 50, False, Path("/run/x.sock"),
                                                "http://127.0.0.1:4321/")
        self.assertIn("--demuxer=lavf", argv)
        lavf = [a for a in argv if a.startswith("--demuxer-lavf-o=")][0]
        wl = re.search(r"format_whitelist=\[([a-z0-9,]+)\]", lavf).group(1).split(",")
        for bad in ("dash", "concat", "sdp", "rtsp", "rtp", "image2", "imf", "mpjpeg"):
            self.assertNotIn(bad, wl)
        self.assertIn("hls", wl)


@unittest.skipUnless(shutil.which("mpv") and shutil.which("ffmpeg"), "mpv/ffmpeg not installed")
class RealMpvLockdownTests(RelayCase):
    """Real mpv (``--ao=null``: never audible) against fakes: plays through the relay, never elsewhere."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="erm-relay-test-")
        cls.mp3 = Path(cls.tmp) / "tone.mp3"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "anullsrc=r=44100:cl=mono", "-t", "8", "-c:a", "libmp3lame", "-b:a", "32k", str(cls.mp3)],
                       check=True, timeout=60)
        cls.long_mp3 = Path(cls.tmp) / "episode.mp3"   # bigger than mpv's 4 MiB cache: seeks need Range
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "anullsrc=r=44100:cl=mono", "-t", "1300", "-c:a", "libmp3lame", "-b:a", "128k",
                        str(cls.long_mp3)], check=True, timeout=120)
        hls = Path(cls.tmp) / "hls"
        hls.mkdir()
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(cls.mp3), "-c:a", "aac",
                        "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                        "-hls_segment_filename", str(hls / "seg%d.ts"), str(hls / "index.m3u8")],
                       check=True, timeout=60)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _mpv(self, proxy_url: str):
        sock_path = Path(self.tmp) / f"mpv-{time.monotonic_ns()}.sock"
        mpv_bin = shutil.which("mpv")
        argv = mpv_player.MpvPlayer.mpv_command(mpv_bin, 0, True, sock_path, proxy_url,
                                                curl=mpv_player.mpv_has_curl_options(mpv_bin))
        argv.insert(1, "--ao=null")
        proc = subprocess.Popen(argv, env=mpv_player.MpvPlayer.mpv_env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        end = time.monotonic() + 5
        while not sock_path.exists() and time.monotonic() < end:
            time.sleep(0.05)
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(sock_path))
        s.settimeout(0.5)
        self.addCleanup(s.close)
        return s

    @staticmethod
    def _ipc(s, cmd):
        s.sendall(json.dumps({"command": cmd}).encode() + b"\n")

    def _wait_prop(self, s, prop, pred, timeout=12.0):
        buf = b""
        end = time.monotonic() + timeout
        n = 0
        while time.monotonic() < end:
            n += 1
            s.sendall(json.dumps({"command": ["get_property", prop], "request_id": 1000 + n}).encode() + b"\n")
            t = time.monotonic() + 0.4
            while time.monotonic() < t:
                try:
                    buf += s.recv(65536)
                except socket.timeout:
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    msg = json.loads(line)
                    if msg.get("request_id") == 1000 + n and msg.get("error") == "success" and pred(msg.get("data")):
                        return msg.get("data")
        return None

    def test_icy_stream_plays_through_relay_with_titles(self):
        audio = self.mp3.read_bytes()
        meta = b"StreamTitle='Fake Artist - Fake Song';"
        meta += b"\x00" * (-len(meta) % 16)
        metaint = 4096

        def icy(conn, req):
            want = b"Icy-MetaData: 1" in req
            conn.sendall(b"ICY 200 OK\r\nContent-Type: audio/mpeg\r\nicy-name: Fake FM\r\n"
                         + (f"icy-metaint: {metaint}\r\n".encode() if want else b"") + b"\r\n")
            out = bytearray()
            for i in range(0, len(audio), metaint):
                out += audio[i:i + metaint]
                if want and len(audio[i:i + metaint]) == metaint:
                    out += bytes([len(meta) // 16]) + meta
            conn.sendall(bytes(out))
        self.up.routes["/icy"] = icy
        r, entry = self.start(self.url("/icy"))
        s = self._mpv(r.proxy_url)
        self._ipc(s, ["loadfile", entry, "replace"])
        title = self._wait_prop(s, "metadata", lambda d: isinstance(d, dict) and "icy-title" in d)
        self.assertIsNotNone(title, "no ICY title through the relay")
        self.assertEqual(title["icy-title"], "Fake Artist - Fake Song")

    def test_on_demand_seek_works_through_relay(self):
        # (mpv may read through a fast loopback answer instead of asking for a new Range; the Range
        # pass-through itself is covered by RelayPolicyTests.test_range_pass_through)
        audio = self.long_mp3.read_bytes()

        def ranged(conn, req):
            m = re.search(rb"Range: bytes=(\d+)-", req)
            start = int(m.group(1)) if m else 0
            data = audio[start:]
            status = "206 Partial Content" if m else "200 OK"
            extra = f"Content-Range: bytes {start}-{len(audio) - 1}/{len(audio)}\r\n" if m else ""
            try:
                conn.sendall(f"HTTP/1.1 {status}\r\nContent-Type: audio/mpeg\r\nAccept-Ranges: bytes\r\n{extra}"
                             f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            except OSError:
                pass
        self.up.routes["/ep.mp3"] = ranged
        r, entry = self.start(self.url("/ep.mp3"))
        s = self._mpv(r.proxy_url)
        self._ipc(s, ["loadfile", entry, "replace"])
        dur = self._wait_prop(s, "duration", lambda d: isinstance(d, (int, float)) and d > 1000)
        self.assertIsNotNone(dur, "episode did not open through the relay")
        self._ipc(s, ["seek", 1200.0, "absolute"])
        pos = self._wait_prop(s, "time-pos", lambda d: isinstance(d, (int, float)) and d >= 1200.5)
        self.assertIsNotNone(pos, "seek did not work through the relay")
        self.assertTrue(all(b"Range: bytes=0-" in q or b"Range: bytes=" in q for q in self.up.requests))

    def test_hls_plays_through_relay_only(self):
        hls = Path(self.tmp) / "hls"
        for f in hls.iterdir():
            ctype = "application/vnd.apple.mpegurl" if f.suffix == ".m3u8" else "video/mp2t"
            data = f.read_bytes()
            self.up.routes[f"/hls/{f.name}"] = reply("HTTP/1.1 200 OK", {"Content-Type": ctype,
                                                                       "Content-Length": str(len(data))}, data)
        r, entry = self.start(self.url("/hls/index.m3u8"))
        s = self._mpv(r.proxy_url)
        self._ipc(s, ["loadfile", entry, "replace"])
        pos = self._wait_prop(s, "time-pos", lambda d: isinstance(d, (int, float)) and d > 2.5, timeout=20)
        self.assertIsNotNone(pos, "HLS did not play through the relay")
        seg_reqs = [q for q in self.up.requests if b"/hls/seg" in q]
        self.assertGreaterEqual(len(seg_reqs), 2)

    def test_mpv_does_not_follow_disguised_manifests_by_itself(self):
        # even if a raw body slipped through, mpv's own parsers are off (--demuxer=lavf), FFmpeg's HLS
        # wants a playlist type or extension the relay never gives raw routes, and dash/concat are not
        # in the demuxer whitelist
        cp = self.canary.port
        stand_in = FakeUpstream()
        self.addCleanup(stand_in.close)
        hls = f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:4,\nhttp://127.0.0.1:{cp}/s.ts\n"
        bodies = {
            "/plain": hls.encode(),
            "/id3": b"ID3\x04\x00\x00\x00\x00\x00\x00" + hls.encode(),
            "/dash": (f'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
                      f'mediaPresentationDuration="PT10S"><Period><AdaptationSet mimeType="audio/mp4">'
                      f'<Representation id="a" bandwidth="1"><BaseURL>http://127.0.0.1:{cp}/a.mp4</BaseURL>'
                      f'</Representation></AdaptationSet></Period></MPD>').encode(),
            "/concat": f"ffconcat version 1.0\nfile 'http://127.0.0.1:{cp}/x.mp3'\n".encode(),
            "/edl": f"# mpv EDL v0\nhttp://127.0.0.1:{cp}/x.mp3\n".encode(),
            "/pls": f"[playlist]\nFile1=http://127.0.0.1:{cp}/x.mp3\n".encode(),
        }
        base = f"http://127.0.0.1:{stand_in.port}"
        for path, body in bodies.items():
            h = reply("HTTP/1.1 200 OK", {"Content-Type": "application/octet-stream",
                                          "Content-Length": str(len(body))}, body)
            stand_in.routes[path] = h
            stand_in.routes[base + path] = h
        s = self._mpv(base + "/")
        for path in bodies:
            self._ipc(s, ["loadfile", base + path, "replace"])
            time.sleep(1.5)
        self.assertEqual(self.canary.connections, 0)
        followed = [q.split(b"\r\n", 1)[0] for q in stand_in.requests if f":{cp}/".encode() in q.split(b"\r\n", 1)[0]]
        self.assertEqual(followed, [], "mpv tried to follow a manifest entry (through the proxy)")

    def test_mpv_never_follows_redirects_or_playlists_by_itself(self):
        # a stand-in "relay" that misbehaves: redirects mpv to the canary, then serves a playlist that
        # names the canary. mpv must not contact the canary in either case (max_redirects=0, and with
        # --http-proxy every other http request comes back to the stand-in, which logs it).
        cp = self.canary.port
        seen: list[bytes] = []
        stand_in = FakeUpstream()
        self.addCleanup(stand_in.close)

        def redirect(conn, req):
            seen.append(req)
            conn.sendall(f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{cp}/x\r\nContent-Length: 0\r\n\r\n".encode())

        def playlist(conn, req):
            seen.append(req)
            body = f"#EXTM3U\nhttp://127.0.0.1:{cp}/a.mp3\n".encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: audio/x-mpegurl\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
        base = f"http://127.0.0.1:{stand_in.port}"
        stand_in.routes["/redir"] = redirect
        stand_in.routes[f"{base}/redir"] = redirect
        stand_in.routes["/list.m3u"] = playlist
        stand_in.routes[f"{base}/list.m3u"] = playlist
        s = self._mpv(base + "/")
        self._ipc(s, ["loadfile", f"{base}/redir", "replace"])
        time.sleep(2.5)
        self._ipc(s, ["loadfile", f"{base}/list.m3u", "replace"])
        time.sleep(3.0)
        self.assertTrue(seen, "mpv did not reach the stand-in at all")
        self.assertEqual(self.canary.connections, 0)
        # max_redirects=0: the redirect target is not requested at all, not even through the proxy
        self.assertFalse([q for q in stand_in.requests if b"/x HTTP/1." in q.split(b"\r\n", 1)[0]])
        # whatever mpv tried next, it came back to the stand-in (proxy), never straight to the canary
        follow = [q for q in stand_in.requests if f":{cp}/".encode() in q.split(b"\r\n", 1)[0]]
        for q in follow:
            self.assertTrue(q.startswith(b"GET http://127.0.0.1:"), q[:80])


class PeerUidTests(RelayCase):
    def test_same_uid_allowed_by_real_proc_net_tcp(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc/net/tcp only")
        self.up.routes["/audio.mp3"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        r, entry = self.start(self.url("/audio.mp3"))
        status, _, body = http_get(r.port, self.target(entry))
        self.assertEqual((status, body), (200, MP3ISH))

    def test_other_uid_rejected_with_403_even_with_valid_token(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc/net/tcp only")
        self.up.routes["/audio.mp3"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        with tempfile.TemporaryDirectory() as td:
            fake_proc = Path(td) / "tcp"
            fake_proc.write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            )
            r = relay.StreamRelay(
                self.url("/audio.mp3"),
                proc_net_tcp_path=str(fake_proc),
            )
            self.addCleanup(r.stop)
            entry = r.start()

            # Missing entry -> fail closed (403)
            status, _, body = http_get(r.port, self.target(entry))
            self.assertEqual((status, body), (403, b""))

            # Entry owned by another UID -> 403
            other_uid = os.getuid() + 1
            srv_hex = relay._proc_tcp_addr("127.0.0.1", r.port)
            with socket.create_connection(("127.0.0.1", r.port), timeout=5) as c:
                cli_port = c.getsockname()[1]
                cli_hex = relay._proc_tcp_addr("127.0.0.1", cli_port)
                fake_proc.write_text(
                    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                    f"   0: {cli_hex} {srv_hex} 01 00000000:00000000 00:00000000 00000000 {other_uid:5d} 0 1 1 0\n"
                )
                c.sendall(f"GET {self.target(entry)} HTTP/1.1\r\nHost: 127.0.0.1:{r.port}\r\n\r\n".encode())
                resp = c.recv(4096)
                self.assertTrue(resp.startswith(b"HTTP/1.1 403 Forbidden"), resp)

            # TIME_WAIT (st=06) owned by current UID -> still rejected (403)
            with socket.create_connection(("127.0.0.1", r.port), timeout=5) as c:
                cli_port = c.getsockname()[1]
                cli_hex = relay._proc_tcp_addr("127.0.0.1", cli_port)
                fake_proc.write_text(
                    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                    f"   0: {cli_hex} {srv_hex} 06 00000000:00000000 00:00000000 00000000 {os.getuid():5d} 0 1 1 0\n"
                )
                c.sendall(f"GET {self.target(entry)} HTTP/1.1\r\nHost: 127.0.0.1:{r.port}\r\n\r\n".encode())
                resp = c.recv(4096)
                self.assertTrue(resp.startswith(b"HTTP/1.1 403 Forbidden"), resp)

            # Matching effective UID in fake file -> 200 OK
            with socket.create_connection(("127.0.0.1", r.port), timeout=5) as c:
                cli_port = c.getsockname()[1]
                cli_hex = relay._proc_tcp_addr("127.0.0.1", cli_port)
                fake_proc.write_text(
                    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                    f"   0: {cli_hex} {srv_hex} 01 00000000:00000000 00:00000000 00000000 {os.geteuid():5d} 0 1 1 0\n"
                )
                c.sendall(f"GET {self.target(entry)} HTTP/1.1\r\nHost: 127.0.0.1:{r.port}\r\n\r\n".encode())
                resp = c.recv(4096)
                self.assertTrue(resp.startswith(b"HTTP/1.1 200 OK"), resp)

    def test_unreadable_proc_net_tcp_fails_closed(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc/net/tcp only")
        self.up.routes["/audio.mp3"] = reply("HTTP/1.1 200 OK", {"Content-Type": "audio/mpeg"}, MP3ISH)
        r = relay.StreamRelay(
            self.url("/audio.mp3"),
            proc_net_tcp_path="/nonexistent/proc/net/tcp",
        )
        self.addCleanup(r.stop)
        entry = r.start()
        status, _, body = http_get(r.port, self.target(entry))
        self.assertEqual((status, body), (403, b""))

    def test_linux_peer_uid_rejects_non_loopback(self):
        self.assertIsNone(relay._linux_peer_uid("10.0.0.2", 12345, "127.0.0.1", 8000))
        self.assertIsNone(relay._linux_peer_uid("127.0.0.1", 12345, "0.0.0.0", 8000))


if __name__ == "__main__":
    unittest.main()
