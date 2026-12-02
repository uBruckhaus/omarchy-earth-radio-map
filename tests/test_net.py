"""Hostile-server tests for radio.net.fetch (the one HTTPS client) and the mpv host pre-check."""

from __future__ import annotations

import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import net  # noqa: E402


def _addrinfo(*ips: str):
    out = []
    for ip in ips:
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 443, 0, 0) if fam == socket.AF_INET6 else (ip, 443)
        out.append((fam, socket.SOCK_STREAM, 6, "", sockaddr))
    return out


class _FakeServer:
    """Serves scripted answers over socketpairs in place of real TLS connections."""

    def __init__(self, handlers):
        self.handlers = list(handlers)
        self.requests: list[bytes] = []
        self.hosts: list[str] = []
        self.threads: list[threading.Thread] = []

    def open_pinned(self, host, port, ips, remaining, ssl_context, watchdog):
        client, server = socket.socketpair()
        watchdog.watch(client)
        self.hosts.append(host)
        handler = self.handlers.pop(0)

        def run():
            try:
                server.settimeout(5)
                req = b""
                while b"\r\n\r\n" not in req:
                    chunk = server.recv(4096)
                    if not chunk:
                        break
                    req += chunk
                self.requests.append(req)
                handler(server)
            except OSError:
                pass
            finally:
                try:
                    server.close()
                except OSError:
                    pass

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return client


def _send(data: bytes):
    def handler(sock):
        sock.sendall(data)
    return handler


def _drip(prefix: bytes, byte: bytes = b"a", every: float = 0.05, seconds: float = 3.0):
    def handler(sock):
        sock.sendall(prefix)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            sock.sendall(byte)
            time.sleep(every)
    return handler


def _endless(prefix: bytes, chunk: bytes, seconds: float = 3.0):
    def handler(sock):
        sock.sendall(prefix)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            sock.sendall(chunk)
    return handler


class FetchHostileServerTests(unittest.TestCase):
    def _fetch(self, handlers, url="https://example.org/x", resolve="93.184.216.34", **kw):
        server = _FakeServer(handlers)
        with mock.patch.object(net, "_open_pinned", server.open_pinned), \
                mock.patch.object(net, "_resolve", return_value=_addrinfo(resolve)):
            return server, net.fetch(url, **kw)

    def _fails(self, kind, handlers, **kw):
        start = time.monotonic()
        with self.assertRaises(net.FetchError) as ctx:
            self._fetch(handlers, **kw)
        self.assertEqual(ctx.exception.kind, kind, ctx.exception.detail)
        return time.monotonic() - start

    def test_normal_and_chunked_answers(self):
        _, body = self._fetch([_send(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")])
        self.assertEqual(body, b"hello")
        _, body = self._fetch([_send(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                                     b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")])
        self.assertEqual(body, b"abcde")
        _, body = self._fetch([_send(b"HTTP/1.0 200 OK\r\n\r\nuntil-close")])
        self.assertEqual(body, b"until-close")

    def test_request_is_pinned_and_plain(self):
        server, _ = self._fetch([_send(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")])
        req = server.requests[0]
        self.assertTrue(req.startswith(b"GET /x HTTP/1.1\r\nHost: example.org\r\n"))
        self.assertIn(b"Accept-Encoding: identity", req)
        self.assertIn(b"Connection: close", req)

    def test_drip_status_line_ends_at_deadline(self):
        took = self._fails("timeout", [_drip(b"HTTP/1.1 2")], timeout=1.0)
        self.assertLess(took, 2.5)

    def test_drip_headers_end_at_deadline(self):
        took = self._fails("timeout", [_drip(b"HTTP/1.1 200 OK\r\nX: ")], timeout=1.0)
        self.assertLess(took, 2.5)

    def test_drip_body_ends_at_deadline(self):
        took = self._fails("timeout", [_drip(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")],
                           timeout=1.0)
        self.assertLess(took, 2.5)

    def test_silent_server(self):
        took = self._fails("timeout", [lambda s: time.sleep(3)], timeout=1.0)
        self.assertLess(took, 2.5)

    def test_endless_headers_are_capped(self):
        self._fails("too_large", [_endless(b"HTTP/1.1 200 OK\r\n", b"X-Fill: " + b"a" * 1000 + b"\r\n")],
                    timeout=5.0)

    def test_endless_header_line_is_capped(self):
        self._fails("too_large", [_endless(b"HTTP/1.1 200 OK\r\nX: ", b"a" * 4096)], timeout=5.0)

    def test_huge_content_length_refused(self):
        self._fails("too_large", [_send(b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999\r\n\r\n")],
                    max_bytes=1024)

    def test_endless_chunked_body_is_capped(self):
        self._fails("too_large", [_endless(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
                                           b"400\r\n" + b"b" * 1024 + b"\r\n")],
                    max_bytes=64 * 1024, timeout=5.0)

    def test_endless_close_delimited_body_is_capped(self):
        self._fails("too_large", [_endless(b"HTTP/1.0 200 OK\r\n\r\n", b"c" * 4096)],
                    max_bytes=64 * 1024, timeout=5.0)

    def test_truncate_mode_returns_cap(self):
        _, body = self._fetch([_endless(b"HTTP/1.0 200 OK\r\n\r\n", b"c" * 4096, seconds=1.0)],
                              max_bytes=10000, allow_truncate=True, timeout=5.0)
        self.assertEqual(len(body), 10000)

    def test_broken_chunking_and_status(self):
        self._fails("protocol", [_send(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n")])
        self._fails("protocol", [_send(b"SSH-2.0-OpenSSH\r\n\r\n")])
        self._fails("protocol", [_send(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n"
                                       b"Content-Length: 1\r\n\r\nx")])

    def test_http_error_status(self):
        with self.assertRaises(net.FetchError) as ctx:
            self._fetch([_send(b"HTTP/1.1 451 Unavailable\r\nContent-Length: 0\r\n\r\n")])
        self.assertEqual((ctx.exception.kind, ctx.exception.status), ("http_status", 451))

    def test_redirect_to_plain_http_or_private_literal_refused(self):
        for loc in (b"http://example.org/", b"https://192.168.1.1/", b"https://127.0.0.1/",
                    b"https://[::ffff:127.0.0.1]/", b"https://localhost/", b"https://2130706433/",
                    b"https://user:pw@example.org/", b"file:///etc/passwd"):
            with self.subTest(loc=loc):
                with self.assertRaises(net.FetchError) as ctx:
                    self._fetch([_send(b"HTTP/1.1 302 Found\r\nLocation: " + loc + b"\r\n\r\n")])
                self.assertIn(ctx.exception.kind, ("invalid_url", "blocked_host"))

    def test_redirect_to_host_resolving_private_refused(self):
        server = _FakeServer([_send(b"HTTP/1.1 302 Found\r\nLocation: https://rebind.example/\r\n\r\n")])

        def resolve(host, port, timeout):
            return _addrinfo("93.184.216.34") if host == "example.org" else _addrinfo("10.0.0.5")

        with mock.patch.object(net, "_open_pinned", server.open_pinned), \
                mock.patch.object(net, "_resolve", side_effect=resolve):
            with self.assertRaises(net.FetchError) as ctx:
                net.fetch("https://example.org/")
        self.assertEqual(ctx.exception.kind, "blocked_host")
        self.assertEqual(server.hosts, ["example.org"])

    def test_redirect_limited_by_allow_host(self):
        with self.assertRaises(net.FetchError) as ctx:
            self._fetch([_send(b"HTTP/1.1 301 Moved\r\nLocation: https://other.example/\r\n\r\n")],
                        allow_host=lambda h: h == "example.org")
        self.assertEqual(ctx.exception.kind, "blocked_host")

    def test_redirect_loop_bounded(self):
        loop = _send(b"HTTP/1.1 302 Found\r\nLocation: /again\r\n\r\n")
        self._fails("too_many_redirects", [loop, loop, loop, loop], max_redirects=3)

    def test_header_injection_refused(self):
        with self.assertRaises(ValueError):
            net.fetch("https://example.org/", headers={"Accept": "x\r\nEvil: 1"})


class ResolvePublicTests(unittest.TestCase):
    def test_private_and_special_answers_refused(self):
        for answers in (["10.1.2.3"], ["93.184.216.34", "192.168.0.1"], ["100.64.1.1"], ["169.254.169.254"],
                        ["::1"], ["::ffff:127.0.0.1"], ["fd00::1"], ["fe80::1"], ["64:ff9b::a00:1"],
                        ["2002:c0a8:101::1"], ["0.0.0.0"], ["224.0.0.1"]):
            with self.subTest(answers=answers), \
                    mock.patch.object(net, "_resolve", return_value=_addrinfo(*answers)):
                with self.assertRaises(net.FetchError):
                    net.resolve_public("stream.example", 443, 1.0)

    def test_local_names_and_odd_literals_refused_without_lookup(self):
        with mock.patch.object(net, "_resolve", side_effect=AssertionError("no lookup")):
            for host in ("localhost", "radio.local", "nas.lan", "x.home.arpa", "127.1", "0x7f.0.0.1",
                         "2130706433", "10.0.0.1"):
                with self.subTest(host=host), self.assertRaises(net.FetchError):
                    net.resolve_public(host, 443, 1.0)

    def test_public_answers_pass(self):
        with mock.patch.object(net, "_resolve", return_value=_addrinfo("93.184.216.34", "2606:2800:220:1::1")):
            self.assertEqual(net.resolve_public("example.org", 443, 1.0), "93.184.216.34")

    def test_host_is_public(self):
        with mock.patch.object(net, "_resolve", return_value=_addrinfo("192.168.178.1")):
            self.assertFalse(net.host_is_public("http://fritz.box:8000/stream"))
        with mock.patch.object(net, "_resolve", return_value=_addrinfo("93.184.216.34")):
            self.assertTrue(net.host_is_public("https://stream.example/live.mp3"))
        with mock.patch.object(net, "_resolve", side_effect=net.FetchError("timeout")):
            self.assertFalse(net.host_is_public("https://slow.example/"))
        self.assertFalse(net.host_is_public("rtmp://stream.example/"))


class MpvStreamPrecheckTests(unittest.TestCase):
    def test_private_stream_host_never_reaches_mpv(self):
        from radio import mpv_player
        from radio.station import RadioStation

        player = mpv_player.MpvPlayer() if hasattr(mpv_player, "MpvPlayer") else None
        if player is None:
            self.skipTest("player class name changed")
        station = RadioStation.from_api_dict({
            "stationuuid": "11111111-2222-3333-4444-555555555555",
            "name": "Rebind FM",
            "url_resolved": "http://rebind.example/stream",
            "geo_lat": 1.0, "geo_long": 1.0,
        })
        self.assertIsNotNone(station)
        done = threading.Event()
        player._on_change = lambda snap: done.set() if snap.status == "error" else None
        with mock.patch.object(mpv_player, "stream_host_check", return_value=False), \
                mock.patch.object(player, "_spawn_and_connect_mpv",
                                  side_effect=AssertionError("mpv must not start")) as spawn:
            player.play(station)
            self.assertTrue(done.wait(3))
        spawn.assert_not_called()
        self.assertEqual(player.snapshot().status, "error")


if __name__ == "__main__":
    unittest.main()
