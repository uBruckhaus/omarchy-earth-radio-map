"""Unit tests for music streaming services (Spotify PKCE, Apple Music, Amazon Music, MPRIS, Ask AI)."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import tests  # noqa: F401 - isolates XDG dirs for all unit tests

from radio.schedules import Recurrence, ScheduleEntry, ScheduleStore
from radio.station import RadioStation
from radio.streaming import (
    AmazonMusicHelper,
    AppleMusicClient,
    SpotifyClient,
    StreamingAuthStore,
    StreamingFavoritesStore,
    StreamingItem,
    generate_pkce_pair,
    parse_mpris_list_names,
    parse_mpris_properties,
    search_configured_streaming,
    streaming_placeholder_station,
)


class TestStreamingModelsAndStores(unittest.TestCase):
    def test_pkce_challenge_generation(self) -> None:
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected)
        self.assertNotIn("=", challenge)

    def test_streaming_item_and_favorites_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "streaming_favorites.json"
            store = StreamingFavoritesStore(path=path)
            item = StreamingItem(
                id="sp123",
                provider="spotify",
                kind="playlist",
                title="Late Night Jazz",
                subtitle="Curator",
                uri="spotify:playlist:sp123",
                duration_sec=0,
            )
            self.assertTrue(store.toggle(item))
            self.assertTrue(store.is_favorite("spotify", "sp123"))

            reloaded = StreamingFavoritesStore(path=path)
            self.assertEqual(len(reloaded.items), 1)
            self.assertEqual(reloaded.items[0].title, "Late Night Jazz")
            self.assertEqual(reloaded.items[0].uri, "spotify:playlist:sp123")

            self.assertFalse(reloaded.toggle(item))
            self.assertEqual(reloaded.items, [])

    def test_streaming_auth_store_0600_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "streaming_auth.json"
            store = StreamingAuthStore(path=path)
            store.set_spotify(
                client_id="cid-123",
                access_token="tok-secret",
                refresh_token="ref-secret",
                expires_at=9999999999,
            )
            store.set_apple_music(developer_token="dev-jwt", user_token="usr-tok")
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)

            reloaded = StreamingAuthStore(path=path)
            self.assertEqual(reloaded.get_spotify()["client_id"], "cid-123")
            self.assertEqual(reloaded.get_apple_music()["developer_token"], "dev-jwt")

    def test_amazon_music_url_validation(self) -> None:
        self.assertEqual(
            AmazonMusicHelper.validate_url("https://music.amazon.com/albums/B0012345"),
            "https://music.amazon.com/albums/B0012345",
        )
        self.assertEqual(
            AmazonMusicHelper.validate_url("https://music.amazon.de/playlists/B09XYZ"),
            "https://music.amazon.de/playlists/B09XYZ",
        )
        self.assertIsNone(AmazonMusicHelper.validate_url("http://music.amazon.com/albums/123"))
        self.assertIsNone(AmazonMusicHelper.validate_url("https://evil.example.com/music.amazon.com"))
        self.assertIsNone(AmazonMusicHelper.validate_url("https://user:pass@music.amazon.com/albums/1"))
        item = AmazonMusicHelper.item_from_url("https://music.amazon.co.uk/tracks/B01", title="UK Track")
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.provider, "amazon_music")
        self.assertEqual(item.title, "UK Track")

    def test_schedule_entry_streaming_uri_roundtrip_and_backwards_compat(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            sched_path = Path(td) / "schedules.json"
            store = ScheduleStore(path=sched_path)
            item = StreamingItem(
                id="trk1",
                provider="spotify",
                kind="track",
                title="Morning Track",
                uri="spotify:track:trk1",
            )
            st = streaming_placeholder_station(item)
            rec = Recurrence.once(int(time.time()) + 3600)
            created = store.create_entry(
                station=st,
                recurrence=rec,
                streaming_uri=item.uri,
                streaming_title=item.title,
                streaming_provider=item.provider,
            )
            self.assertEqual(created.streaming_uri, "spotify:track:trk1")

            reloaded = ScheduleStore(path=sched_path)
            entries = reloaded.entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].streaming_uri, "spotify:track:trk1")
            self.assertEqual(entries[0].streaming_title, "Morning Track")
            self.assertEqual(entries[0].streaming_provider, "spotify")

            # Backwards-compat: existing JSON without streaming_* keys
            legacy_dict = {
                "id": "sched-0123456789ab",
                "enabled": True,
                "source": "manual",
                "station": RadioStation(
                    uuid="radio-1",
                    name="Radio One",
                    stream_url="https://stream.example.com/live.mp3",
                ).to_dict(),
                "label": "",
                "schedule": rec.to_dict(),
                "duration_min": 0,
                "programme": None,
                "next_fire_epoch": 1_700_003_600,
                "created_at": 1_700_000_000,
                "last_fired_at": 0,
                "last_status": "",
            }
            legacy_entry = ScheduleEntry.from_dict(legacy_dict)
            self.assertIsNotNone(legacy_entry)
            assert legacy_entry is not None
            self.assertEqual(legacy_entry.streaming_uri, "")
            self.assertEqual(legacy_entry.streaming_title, "")
            self.assertEqual(legacy_entry.streaming_provider, "")

    def test_mpris_bridge_parsing(self) -> None:
        raw_names = "(['org.freedesktop.DBus', 'org.mpris.MediaPlayer2.spotify', 'org.mpris.MediaPlayer2.EarthRadioMap'],)"
        buses = parse_mpris_list_names(raw_names)
        self.assertEqual(buses, ["org.mpris.MediaPlayer2.spotify"])

        raw_props = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Midnight City'>, "
            "'xesam:artist': <['M83']>, "
            "'xesam:album': <'Hurry Up'>, "
            "'mpris:artUrl': <'https://i.scdn.co/image/abc'>}>},)"
        )
        info = parse_mpris_properties(raw_props, bus_name="org.mpris.MediaPlayer2.spotify")
        self.assertTrue(info["playing"])
        self.assertEqual(info["provider"], "spotify")
        self.assertEqual(info["title"], "Midnight City")
        self.assertEqual(info["artist"], "M83")
        self.assertEqual(info["artwork_url"], "https://i.scdn.co/image/abc")

    def test_mpris_browser_and_cider_provider_detection(self) -> None:
        raw_apple_art = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Time'>, "
            "'mpris:artUrl': <'https://is1-ssl.mzstatic.com/image/thumb/cover.jpg'>}>},)"
        )
        self.assertEqual(
            parse_mpris_properties(raw_apple_art, bus_name="org.mpris.MediaPlayer2.chromium")["provider"],
            "apple_music",
        )

        raw_apple_url = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Time'>, "
            "'xesam:url': <'https://music.apple.com/de/album/test/12345'>}>},)"
        )
        self.assertEqual(
            parse_mpris_properties(raw_apple_url, bus_name="org.mpris.MediaPlayer2.firefox")["provider"],
            "apple_music",
        )

        raw_spotify_url = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Song'>, "
            "'xesam:url': <'https://open.spotify.com/track/abc123'>}>},)"
        )
        self.assertEqual(
            parse_mpris_properties(raw_spotify_url, bus_name="org.mpris.MediaPlayer2.chromium")["provider"],
            "spotify",
        )

        raw_amazon_url = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Track'>, "
            "'xesam:url': <'https://music.amazon.de/albums/B0012345'>}>},)"
        )
        self.assertEqual(
            parse_mpris_properties(raw_amazon_url, bus_name="org.mpris.MediaPlayer2.chromium")["provider"],
            "amazon_music",
        )

        raw_cider = "({'PlaybackStatus': <'Playing'>, 'Metadata': <{'xesam:title': <'Hello'>}>},)"
        self.assertEqual(
            parse_mpris_properties(raw_cider, bus_name="org.mpris.MediaPlayer2.cider")["provider"],
            "apple_music",
        )

        raw_spoof = (
            "({'PlaybackStatus': <'Playing'>, "
            "'Metadata': <{'xesam:title': <'Spoof'>, "
            "'xesam:url': <'https://evil.example/music.apple.com/track/1'>, "
            "'mpris:artUrl': <'https://evil.example/mzstatic.com/a.jpg'>}>},)"
        )
        self.assertEqual(
            parse_mpris_properties(raw_spoof, bus_name="org.mpris.MediaPlayer2.chromium")["provider"],
            "mpris",
        )

    def test_ask_ai_streaming_search_configured_vs_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = StreamingAuthStore(path=Path(td) / "auth.json")
            favs = StreamingFavoritesStore(path=Path(td) / "favs.json")
            sp = SpotifyClient(auth)
            am = AppleMusicClient(auth)

            # Unconfigured and no favorites -> empty
            self.assertEqual(
                search_configured_streaming(
                    "Miles Davis",
                    spotify_client=sp,
                    apple_client=am,
                    favorites_store=favs,
                ),
                [],
            )

            # Add Amazon Music favorite -> matched even without Spotify/Apple tokens
            amz = AmazonMusicHelper.item_from_url(
                "https://music.amazon.com/albums/B0001",
                title="Miles Davis Kind of Blue",
            )
            assert amz is not None
            favs.add(amz)

            # Configure Spotify & Apple Music with mocked search responses
            auth.set_spotify(client_id="cid", access_token="tok", expires_at=9999999999)
            auth.set_apple_music(developer_token="dev-jwt")
            sp.search = MagicMock(
                return_value=[
                    StreamingItem(
                        id="sp-t1",
                        provider="spotify",
                        kind="track",
                        title="So What",
                        subtitle="Miles Davis",
                        uri="spotify:track:sp-t1",
                    )
                ]
            )
            am.search_catalog = MagicMock(
                return_value=[
                    StreamingItem(
                        id="am-a1",
                        provider="apple_music",
                        kind="album",
                        title="Birth of the Cool",
                        subtitle="Miles Davis",
                        uri="https://music.apple.com/us/album/123",
                    )
                ]
            )

            results = search_configured_streaming(
                "Miles Davis",
                spotify_client=sp,
                apple_client=am,
                favorites_store=favs,
            )
            providers = [r.provider for r in results]
            self.assertIn("amazon_music", providers)
            self.assertIn("spotify", providers)
            self.assertIn("apple_music", providers)
            self.assertEqual(len(results), 3)

    def test_mpris_double_quoted_apostrophe_title(self) -> None:
        raw = """({'PlaybackStatus': <'Playing'>, 'xesam:title': <"Don't Stop">, 'xesam:artist': <["Fleetwood Mac"]>},)"""
        info = parse_mpris_properties(raw, bus_name="org.mpris.MediaPlayer2.spotify")
        self.assertEqual(info["title"], "Don't Stop")
        self.assertEqual(info["artist"], "Fleetwood Mac")
        self.assertTrue(info["playing"])

    def test_spotify_uri_to_web_url(self) -> None:
        from radio.streaming import spotify_uri_to_web_url

        self.assertEqual(
            spotify_uri_to_web_url("spotify:track:6rqhFgbbKwnb9MLmUQDhG6"),
            "https://open.spotify.com/track/6rqhFgbbKwnb9MLmUQDhG6",
        )
        self.assertEqual(
            spotify_uri_to_web_url("spotify:playlist:abc123"),
            "https://open.spotify.com/playlist/abc123",
        )
        self.assertEqual(
            spotify_uri_to_web_url("spotify:invalid"),
            "https://open.spotify.com/",
        )

    def test_no_redirect_handler_refuses_302(self) -> None:
        import urllib.error
        import urllib.request
        from radio.streaming import _NoRedirectHandler

        handler = _NoRedirectHandler()
        req = urllib.request.Request("https://api.spotify.com/v1/me")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/evil")
        self.assertEqual(ctx.exception.code, 302)

    def test_invalidate_pending_auth_blocks_stale_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = StreamingAuthStore(path=Path(td) / "auth.json")
            auth.set_spotify(client_id="cid", access_token="old", refresh_token="ref", expires_at=1)
            sp = SpotifyClient(auth)

            def fake_http(url, *, method="GET", headers=None, data=None, timeout=10.0):
                sp.invalidate_pending_auth()
                auth.clear_spotify()
                return 200, {"access_token": "stale-new", "expires_in": 3600}

            with unittest.mock.patch("radio.streaming._https_request_json", side_effect=fake_http):
                self.assertIsNone(sp.refresh_access_token())
            self.assertEqual(auth.get_spotify().get("access_token", ""), "")
            self.assertEqual(auth.get_spotify()["refresh_token"], "")

    def test_is_https_url_rejects_malformed_port_and_amazon_tld_allowlist(self) -> None:
        from radio.streaming import _is_https_url

        self.assertFalse(_is_https_url("https://music.amazon.com:99999/albums/B1"))
        self.assertFalse(_is_https_url("https://music.amazon.com:abc/albums/B1"))
        self.assertIsNone(AmazonMusicHelper.validate_url("https://music.amazon.xyz/albums/B1"))
        self.assertIsNotNone(AmazonMusicHelper.validate_url("https://music.amazon.de/albums/B1"))

    def test_schedule_streaming_uri_1024_roundtrip(self) -> None:
        from radio.schedules import Recurrence, ScheduleStore, local_zone
        from radio.station import RadioStation

        with tempfile.TemporaryDirectory() as td:
            store = ScheduleStore(Path(td) / "schedules.json", zone=local_zone, clock=lambda: 1700000000)
            st = RadioStation(
                uuid="custom-stream-1",
                name="Stream",
                stream_url="https://open.spotify.com/",
                homepage="",
                tags=(),
                country="",
                country_code="",
                state="",
                language="",
                codec="",
                bitrate=0,
                votes=0,
                lat=None,
                lon=None,
            )
            long_url = "https://music.amazon.com/playlists/" + ("A" * 700)
            entry = store.create_entry(
                station=st,
                recurrence=Recurrence.once(1700003600),
                streaming_uri=long_url,
                streaming_title="Long",
                streaming_provider="amazon_music",
            )
            self.assertEqual(entry.streaming_uri, long_url)
            loaded = ScheduleStore(Path(td) / "schedules.json", zone=local_zone, clock=lambda: 1700000000).load()
            self.assertEqual(loaded.entries[0].streaming_uri, long_url)

    def test_default_apple_storefront_prefers_region(self) -> None:
        from radio.streaming import _default_apple_storefront

        with unittest.mock.patch("locale.getlocale", return_value=("en_GB", "UTF-8")):
            self.assertEqual(_default_apple_storefront(), "gb")
        with unittest.mock.patch("locale.getlocale", return_value=("de_AT", "UTF-8")):
            self.assertEqual(_default_apple_storefront(), "at")
        with unittest.mock.patch("locale.getlocale", return_value=("pt_BR", "UTF-8")):
            self.assertEqual(_default_apple_storefront(), "br")

    def test_exchange_code_aborts_if_disconnected_mid_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth = StreamingAuthStore(path=Path(td) / "auth.json")
            sp = SpotifyClient(auth)

            def fake_http(url, *, method="GET", headers=None, data=None, timeout=10.0):
                sp.invalidate_pending_auth()
                return 200, {"access_token": "tok", "refresh_token": "ref", "expires_in": 3600}

            with unittest.mock.patch("radio.streaming._https_request_json", side_effect=fake_http):
                with self.assertRaises(RuntimeError):
                    sp.exchange_code(
                        client_id="cid",
                        code="abc",
                        redirect_uri="http://127.0.0.1:8888/callback",
                        code_verifier="ver",
                        expected_gen=0,
                    )
            self.assertEqual(auth.get_spotify().get("access_token", ""), "")

    def test_https_request_json_reports_timeout_when_watchdog_fired(self) -> None:
        import urllib.request
        from radio.streaming import _https_request_json

        class _FakeWatchdog:
            def __init__(self, _secs: float) -> None:
                self.fired = True
                self.cancelled = False

            def watch(self, _sock) -> None:
                pass

            def unwatch(self, _sock) -> None:
                pass

            def cancel(self) -> None:
                self.cancelled = True

        fake_wd = _FakeWatchdog(0.5)

        class _FakeOpener:
            def open(self, _req, timeout=None):
                raise OSError("socket shutdown")

        with (
            unittest.mock.patch("radio.streaming._DeadlineWatchdog", return_value=fake_wd),
            unittest.mock.patch.object(urllib.request, "build_opener", return_value=_FakeOpener()),
        ):
            with self.assertRaises(TimeoutError):
                _https_request_json("https://api.spotify.com/v1/me", timeout=0.5)
        self.assertTrue(fake_wd.cancelled)

    def test_https_request_json_real_handler_no_duplicate_timeout_and_keeps_watch(self) -> None:
        import http.client
        import io
        from radio.streaming import _https_request_json

        watched_events: list[str] = []

        class _FakeWatchdog:
            def __init__(self, _secs: float) -> None:
                self.fired = False

            def watch(self, _sock) -> None:
                watched_events.append("watch")

            def unwatch(self, _sock) -> None:
                watched_events.append("unwatch")

            def cancel(self) -> None:
                watched_events.append("cancel")

        class _FakeSock:
            def settimeout(self, _t: float) -> None:
                pass

            def close(self) -> None:
                pass

        class _FakeResp(io.BytesIO):
            code = 200
            status = 200
            reason = "OK"
            headers = http.client.HTTPMessage()
            msg = headers

            def __init__(self, data: bytes) -> None:
                super().__init__(data)
                self.fp = None

            def info(self):
                return self.headers

            def getheader(self, name: str, default=None):
                return default

            def getheaders(self):
                return []

        def _fake_connect(self_conn) -> None:
            self_conn.sock = _FakeSock()

        def _fake_request(self_conn, method, url, body=None, headers=None, encode_chunked=False):
            self_conn.connect()

        def _fake_getresponse(self_conn):
            # Simulate do_open closing the connection object before body read begins.
            return _FakeResp(b'{"ok": true}')

        with (
            unittest.mock.patch("radio.streaming._DeadlineWatchdog", _FakeWatchdog),
            unittest.mock.patch.object(http.client.HTTPSConnection, "connect", _fake_connect),
            unittest.mock.patch.object(http.client.HTTPSConnection, "request", _fake_request),
            unittest.mock.patch.object(http.client.HTTPSConnection, "getresponse", _fake_getresponse),
        ):
            status, payload = _https_request_json("https://api.spotify.com/v1/me", timeout=2.0)

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertIn("watch", watched_events)
        self.assertNotIn("unwatch", watched_events)
        self.assertEqual(watched_events[-1], "cancel")

    def test_apple_and_spotify_item_from_url_validation(self) -> None:
        from radio.streaming import AppleMusicClient, SpotifyClient

        am_song = AppleMusicClient.item_from_url(
            "https://music.apple.com/de/album/the-dark-side-of-the-moon/1065973699?i=1065973706"
        )
        self.assertIsNotNone(am_song)
        assert am_song is not None
        self.assertEqual(am_song.provider, "apple_music")
        self.assertEqual(am_song.kind, "track")
        self.assertEqual(am_song.id, "apple:track:1065973706")
        self.assertIn("Dark Side", am_song.title)

        am_pl = AppleMusicClient.item_from_url(
            "https://music.apple.com/us/playlist/chill-vibes/pl.u-abc123"
        )
        self.assertIsNotNone(am_pl)
        assert am_pl is not None
        self.assertEqual(am_pl.kind, "playlist")
        self.assertEqual(am_pl.id, "apple:playlist:pl.u-abc123")

        self.assertIsNone(AppleMusicClient.item_from_url("http://music.apple.com/us/song/foo/123"))
        self.assertIsNone(AppleMusicClient.item_from_url("https://evil.example/us/song/foo/123"))
        self.assertIsNone(AppleMusicClient.item_from_url("https://user:pass@music.apple.com/us/song/foo/123"))

        sp_track = SpotifyClient.item_from_url(
            "https://open.spotify.com/intl-de/track/4uLU6hMCjMI75M1A2tKUQC?si=xyz"
        )
        self.assertIsNotNone(sp_track)
        assert sp_track is not None
        self.assertEqual(sp_track.provider, "spotify")
        self.assertEqual(sp_track.kind, "track")
        self.assertEqual(sp_track.uri, "spotify:track:4uLU6hMCjMI75M1A2tKUQC")

        sp_uri = SpotifyClient.item_from_url("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M", title="Today Hits")
        self.assertIsNotNone(sp_uri)
        assert sp_uri is not None
        self.assertEqual(sp_uri.title, "Today Hits")
        self.assertEqual(sp_uri.kind, "playlist")

        self.assertIsNone(SpotifyClient.item_from_url("http://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"))
        self.assertIsNone(SpotifyClient.item_from_url("https://evil.example/track/4uLU6hMCjMI75M1A2tKUQC"))
        self.assertIsNone(SpotifyClient.item_from_url("https://u:p@open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"))
        self.assertIsNone(SpotifyClient.item_from_url("https://open.spotify.com:8443/track/4uLU6hMCjMI75M1A2tKUQC"))
        self.assertIsNone(SpotifyClient.item_from_url("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC/extra"))
        self.assertIsNone(SpotifyClient.item_from_url("spotify:track:short"))

        # Strict Apple Music positional validation
        self.assertIsNotNone(AppleMusicClient.item_from_url("https://music.apple.com/us/song/playlist/123"))
        self.assertIsNone(AppleMusicClient.item_from_url("https://music.apple.com:8443/us/song/foo/123"))
        self.assertIsNone(AppleMusicClient.item_from_url("https://music.apple.com/us/song/foo/not-numeric"))
        self.assertIsNone(AppleMusicClient.item_from_url("https://music.apple.com/us/playlist/foo/bad-id"))

    def test_spotify_invalid_grant_cleanup_stale_overwrite_and_playback_fallback(self) -> None:
        from radio.streaming import SpotifyClient, StreamingAuthStore

        with tempfile.TemporaryDirectory() as tmp:
            auth = StreamingAuthStore(Path(tmp) / "auth.json")
            auth.set_spotify(
                client_id="cid1",
                access_token="expired",
                refresh_token="old-ref",
                expires_at=1,
            )
            sp = SpotifyClient(auth)

            # Signed-out / 403 fallback opens external URL instead of failing
            with unittest.mock.patch("radio.streaming._open_external_url", return_value=True) as m_open:
                with unittest.mock.patch.object(sp, "_api", return_value=(403, None)):
                    self.assertEqual(
                        sp.play_with_outcome("spotify:track:4uLU6hMCjMI75M1A2tKUQC"),
                        "opened_external",
                    )
                self.assertEqual(m_open.call_count, 1)

            # Stale refresh must NOT overwrite a newer account's refresh token
            def _stale_refresh(*_args, **_kw):
                auth.set_spotify(
                    client_id="cid2",
                    access_token="new-acct-acc",
                    refresh_token="new-acct-ref",
                    expires_at=4102444800,
                )
                return 200, {"access_token": "stale-acc", "expires_in": 3600}

            with unittest.mock.patch("radio.streaming._https_request_json", side_effect=_stale_refresh):
                self.assertIsNone(sp.refresh_access_token(force=True))
            self.assertEqual(auth.get_spotify()["refresh_token"], "new-acct-ref")

            # invalid_grant clears access/refresh tokens while preserving client_id
            with unittest.mock.patch(
                "radio.streaming._https_request_json",
                return_value=(400, {"error": "invalid_grant"}),
            ):
                self.assertIsNone(sp.refresh_access_token(force=True))
            after = auth.get_spotify()
            self.assertEqual(after["client_id"], "cid2")
            self.assertEqual(after["access_token"], "")
            self.assertEqual(after["refresh_token"], "")

            # Signed-out playback opens canonical web URL
            with unittest.mock.patch("radio.streaming._open_external_url", return_value=True) as m_open:
                self.assertEqual(
                    sp.play_with_outcome("spotify:track:4uLU6hMCjMI75M1A2tKUQC"),
                    "opened_external",
                )
                self.assertIn("open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC", m_open.call_args.args[0])

    def test_apple_music_rejects_non_apple_urls_and_malformed_durations(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            auth = StreamingAuthStore(Path(tmp) / "auth.json")
            auth.set_apple_music(developer_token="dev-jwt")
            am = AppleMusicClient(auth)

            # open_item refuses arbitrary https hosts and only allows Apple Music hosts with a path
            with unittest.mock.patch("radio.streaming._open_external_url", return_value=True) as m_open:
                self.assertFalse(am.open_item("https://evil.example/phish"))
                self.assertFalse(am.open_item("https://music.apple.com/"))
                self.assertFalse(am.open_item("https://music.apple.com:8443/us/song/123"))
                self.assertTrue(am.open_item("https://music.apple.com/us/song/123"))
                self.assertEqual(m_open.call_count, 1)

            # search_catalog & search_tracks drop non-Apple URLs and tolerate bad durationInMillis
            catalog_reply = {
                "results": {
                    "songs": {
                        "data": [
                            {
                                "id": "evil1",
                                "attributes": {
                                    "name": "Evil Redirect",
                                    "artistName": "Attacker",
                                    "url": "https://evil.example/landing",
                                    "durationInMillis": 180000,
                                },
                            },
                            {
                                "id": "good1",
                                "attributes": {
                                    "name": "Good Song",
                                    "artistName": "Artist",
                                    "url": "https://music.apple.com/us/song/good1",
                                    "durationInMillis": "not-a-number",
                                },
                            },
                            {
                                "id": "good2",
                                "attributes": {
                                    "name": "Second Song",
                                    "artistName": "Artist",
                                    "url": "https://music.apple.com/us/song/good2",
                                    "durationInMillis": 210000,
                                },
                            },
                        ]
                    }
                }
            }
            with unittest.mock.patch.object(am, "_api", return_value=(200, catalog_reply)):
                cat_items = am.search_catalog("test")
                self.assertEqual([i.id for i in cat_items], ["good1", "good2"])
                self.assertEqual(cat_items[0].duration_sec, 0)
                self.assertEqual(cat_items[1].duration_sec, 210)
                track_items = am.search_tracks(query="test")
                self.assertEqual([i.id for i in track_items], ["good1", "good2"])

            # search_public_itunes_tracks rejects non-Apple trackViewUrl
            itunes_body = json.dumps(
                {
                    "results": [
                        {
                            "trackId": 1,
                            "trackName": "Phish",
                            "artistName": "Bad",
                            "trackViewUrl": "https://evil.example/track/1",
                            "trackTimeMillis": 120000,
                        },
                        {
                            "trackId": 2,
                            "trackName": "Valid Track",
                            "artistName": "Good",
                            "trackViewUrl": "https://music.apple.com/us/album/valid/2?i=2",
                            "trackTimeMillis": "bad",
                        },
                    ]
                }
            ).encode("utf-8")
            with unittest.mock.patch("radio.net.fetch", return_value=itunes_body):
                pub_items = am.search_public_itunes_tracks(query="test")
                self.assertEqual([i.id for i in pub_items], ["2"])
                self.assertEqual(pub_items[0].duration_sec, 0)

            # Huge integer (10**400), infinite float, and string durations must not raise
            from radio.streaming import _duration_sec_from_ms, _spotify_episode_item, _spotify_track_item

            self.assertEqual(_duration_sec_from_ms(10**400), 86400 * 7)
            self.assertEqual(_duration_sec_from_ms(float("inf")), 0)
            self.assertEqual(_duration_sec_from_ms("not-a-number"), 0)
            tr = _spotify_track_item({"id": "t1", "name": "T", "uri": "spotify:track:abc123", "duration_ms": "bad"})
            self.assertIsNotNone(tr)
            self.assertEqual(tr.duration_sec, 0)
            ep = _spotify_episode_item(
                {
                    "id": "e1",
                    "name": "E",
                    "uri": "spotify:episode:abc123",
                    "duration_ms": float("inf"),
                    "resume_point": {"resume_position_ms": float("inf")},
                }
            )
            self.assertIsNotNone(ep)
            self.assertEqual(ep.duration_sec, 0)

            # Spotify play_with_outcome refuses arbitrary https hosts
            sp = SpotifyClient(auth)
            with unittest.mock.patch("radio.streaming._open_external_url", return_value=True) as m_sp_open:
                self.assertEqual(sp.play_with_outcome("https://evil.example/phish"), "failed")
                self.assertEqual(sp.play_with_outcome("spotify:evil:abc123"), "failed")
                self.assertEqual(m_sp_open.call_count, 0)
                self.assertEqual(
                    sp.play_with_outcome("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"),
                    "opened_external",
                )
                self.assertEqual(m_sp_open.call_count, 1)


if __name__ == "__main__":
    unittest.main()
