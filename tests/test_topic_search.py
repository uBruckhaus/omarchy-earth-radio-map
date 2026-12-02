"""Unit & security tests for modular Topic Search, TopicQueueStore, On-Demand MpvPlayer seek/EOF, and MPRIS."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio.mpris import IFACE_PLAYER, OBJECT_PATH, MprisService
from radio.mpv_player import MpvPlayer, PlaybackSnapshot
from radio.radio_browser import RadioBrowserClient
from radio.stores import TopicQueueStore
from radio.topic_search import (
    CURATED_RSS_FEEDS,
    MAX_RESPONSE_BYTES,
    ArdAudiothekProvider,
    AudioContribution,
    ItunesPodcastProvider,
    ProviderFetchError,
    PublicRadioRssProvider,
    RssFeedSpec,
    TopicSearchAggregator,
    TopicSearchProvider,
    TopicSearchQuery,
    _close_truncated_rss,
    canonical_broadcaster,
    format_duration,
    is_safe_https_url,
    parse_date_to_iso,
    parse_duration_seconds,
    parse_rss_feed,
    parse_safe_xml,
    score_contribution_relevance,
    strip_html,
)


def _sample_contribution(
    *,
    cid: str = "ard-1",
    title: str = "Klimawandel im Fokus",
    broadcaster: str = "ARD · WDR 5",
    show_title: str = "Quarks",
    summary: str = "Aktuelle Erkenntnisse zur Klimaforschung.",
    published_at: str = "2026-11-20T10:00:00Z",
    duration_sec: int = 1230,
    language: str = "de",
    audio_url: str = "https://cdn.example.org/klima-1.mp3",
    cover_url: str = "https://img.example.org/cover.jpg",
    web_url: str = "https://www.ardaudiothek.de/episode/1/",
    provider_id: str = "ard_audiothek",
) -> AudioContribution:
    return AudioContribution(
        id=cid,
        title=title,
        broadcaster=broadcaster,
        show_title=show_title,
        summary=summary,
        published_at=published_at,
        duration_sec=duration_sec,
        language=language,
        audio_url=audio_url,
        cover_url=cover_url,
        web_url=web_url,
        provider_id=provider_id,
    )


class TestAudioContributionAndHelpers(unittest.TestCase):
    def test_https_url_validation_and_roundtrip(self) -> None:
        self.assertTrue(is_safe_https_url("https://podcasts.example.org/ep1.mp3"))
        self.assertFalse(is_safe_https_url("http://podcasts.example.org/ep1.mp3"))
        self.assertFalse(is_safe_https_url("https://127.0.0.1/ep1.mp3"))
        self.assertFalse(is_safe_https_url("https://localhost/ep1.mp3"))
        self.assertFalse(is_safe_https_url("javascript:alert(1)"))
        self.assertFalse(is_safe_https_url("-https://example.org/ep1.mp3"))

        c = _sample_contribution()
        rebuilt = AudioContribution.from_dict(c.to_dict())
        self.assertEqual(rebuilt, c)

        # Unsafe cover_url/web_url are stripped, unsafe audio_url rejects entire record
        bad_meta = c.to_dict()
        bad_meta["cover_url"] = "http://insecure.example.org/c.jpg"
        bad_meta["web_url"] = "javascript:alert(1)"
        cleaned = AudioContribution.from_dict(bad_meta)
        self.assertIsNotNone(cleaned)
        assert cleaned is not None
        self.assertEqual(cleaned.cover_url, "")
        self.assertEqual(cleaned.web_url, "")

        bad_audio = c.to_dict()
        bad_audio["audio_url"] = "http://insecure.example.org/a.mp3"
        self.assertIsNone(AudioContribution.from_dict(bad_audio))

    def test_to_station_and_report_click_guard(self) -> None:
        c = _sample_contribution(cid="ard-42")
        st = c.to_station()
        self.assertEqual(st.uuid, "topic-ard-42")
        self.assertTrue(st.is_on_demand)
        self.assertFalse(st.has_geo)
        self.assertEqual(st.stream_url, c.audio_url)

        client = RadioBrowserClient(cache_path=Path(tempfile.gettempdir()) / "erm-never-written.json")
        with mock.patch.object(client, "_get_json") as mock_get:
            client.report_click(st.uuid)
            mock_get.assert_not_called()

    def test_date_duration_and_broadcaster_helpers(self) -> None:
        self.assertEqual(parse_date_to_iso("Mon, 23 Nov 2026 10:15:00 +0100"), "2026-11-23T09:15:00Z")
        self.assertEqual(parse_date_to_iso("2026-11-23T10:59:02+01:00"), "2026-11-23T09:59:02Z")
        self.assertEqual(parse_duration_seconds("01:02:03"), 3723)
        self.assertEqual(parse_duration_seconds("15:30"), 930)
        self.assertEqual(parse_duration_seconds("420"), 420)
        # Overflow / non-finite / giant numeric inputs handled safely without exceptions
        self.assertEqual(parse_duration_seconds(float("inf")), 0)
        self.assertEqual(parse_duration_seconds("1e999"), 0)
        self.assertEqual(parse_duration_seconds("9" * 5000), 0)
        self.assertEqual(format_duration(930), "15:30")
        self.assertEqual(format_duration(3723), "1:02:03")
        self.assertEqual(canonical_broadcaster("Dlf Kultur"), "Dlf")
        self.assertEqual(canonical_broadcaster("Deutschlandfunk Nova"), "Dlf")
        self.assertEqual(canonical_broadcaster("ARD · hr INFO"), "ARD")
        self.assertEqual(canonical_broadcaster("ORF Ö1"), "ORF")
        # Linear-time HTML stripping on pathological repeated '<'
        t0 = time.monotonic()
        stripped = strip_html("<" * 50000 + "hello")
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertIsInstance(stripped, str)


class TestTopicSearchProviders(unittest.TestCase):
    def test_ard_audiothek_graphql_parser_and_dlf_detection(self) -> None:
        payload = {
            "data": {
                "search": {
                    "items": {
                        "nodes": [
                            {
                                "id": "11600219",
                                "title": "Klima-Konferenz in Antalya",
                                "summary": "<p>Ein Rückblick auf die <b>Klimakonferenz</b>.</p>",
                                "duration": 1305,
                                "publishDate": "2026-11-23T10:59:02+01:00",
                                "sharingUrl": "https://www.ardsounds.de/episode/1/",
                                "image": {"url1X1": "https://api.ardmediathek.de/img?w={width}"},
                                "programSet": {
                                    "title": "hr INFO Das Thema",
                                    "publicationService": {"title": "hr INFO"},
                                },
                                "audios": [
                                    {"url": "https://swr-dl.ard-mcdn.de/ep1.mp3", "mimeType": "audio/mp3"}
                                ],
                            },
                            {
                                "id": "222",
                                "title": "KI in der Medizin",
                                "summary": "Chancen und Risiken.",
                                "duration": 900,
                                "publishDate": "2026-11-22T08:00:00Z",
                                "sharingUrl": "https://www.deutschlandfunkkultur.de/ep2",
                                "image": {"url1X1": "https://img.example.org/{width}.jpg"},
                                "programSet": {
                                    "title": "Studio 9",
                                    "publicationService": {"title": "Deutschlandfunk Kultur"},
                                },
                                "audios": [
                                    {"downloadUrl": "https://dlf.example.org/ep2.mp3", "mimeType": "audio/mpeg"}
                                ],
                            },
                            {
                                "id": "333",
                                "title": "Unsafe Hostile",
                                "summary": "Should be dropped",
                                "duration": 60,
                                "audios": [{"url": "http://127.0.0.1/evil.mp3", "mimeType": "audio/mp3"}],
                            },
                        ]
                    }
                }
            }
        }
        prov = ArdAudiothekProvider()
        items = prov.parse_response(payload)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].id, "ard-11600219")
        self.assertEqual(items[0].broadcaster, "ARD · hr INFO")
        self.assertEqual(items[0].show_title, "hr INFO Das Thema")
        self.assertEqual(items[0].cover_url, "https://api.ardmediathek.de/img?w=256")
        self.assertEqual(items[0].summary, "Ein Rückblick auf die Klimakonferenz.")
        self.assertEqual(items[1].broadcaster, "Dlf Kultur")
        self.assertEqual(items[1].audio_url, "https://dlf.example.org/ep2.mp3")

        # Broadcaster filtering separates Dlf vs ARD cleanly
        dlf_only = prov.parse_response(payload, broadcaster_filter="Dlf")
        self.assertEqual([i.id for i in dlf_only], ["ard-222"])
        ard_only = prov.parse_response(payload, broadcaster_filter="ARD")
        self.assertEqual([i.id for i in ard_only], ["ard-11600219"])

    def test_rss_parser_xxe_rejection_and_byte_cap(self) -> None:
        feed = RssFeedSpec("https://www.deutschlandfunk.de/podcast-104.xml", "Dlf", "Dlf", "Der Tag", "de")
        xml_ok = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
          <channel>
            <title>Der Tag</title>
            <itunes:image href="https://dlf.example.org/ch.jpg"/>
            <item>
              <title>Klima und Energie im Wandel</title>
              <guid>dlf-guid-1</guid>
              <link>https://www.deutschlandfunk.de/story-1</link>
              <pubDate>Mon, 23 Nov 2026 18:00:00 +0100</pubDate>
              <description><![CDATA[<p>Bericht &amp; Analyse zur <b>Energiewende</b>.</p>]]></description>
              <itunes:duration>18:45</itunes:duration>
              <enclosure url="https://podcast-mp3.dradio.de/podcast/ep1.mp3" type="audio/mpeg" length="12345"/>
            </item>
            <item>
              <title>Insecure HTTP item</title>
              <enclosure url="http://insecure.example.org/bad.mp3" type="audio/mpeg"/>
            </item>
          </channel>
        </rss>"""
        parsed = parse_rss_feed(xml_ok, feed)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].broadcaster, "Dlf")
        self.assertEqual(parsed[0].show_title, "Der Tag")
        self.assertEqual(parsed[0].duration_sec, 18 * 60 + 45)
        self.assertEqual(parsed[0].summary, "Bericht & Analyse zur Energiewende.")
        self.assertEqual(parsed[0].cover_url, "https://dlf.example.org/ch.jpg")
        self.assertEqual(parsed[0].published_at, "2026-11-23T17:00:00Z")

        # XXE / DOCTYPE / ENTITY payloads must be rejected BEFORE parsing
        xxe_doctype = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel/></rss>'
        with self.assertRaises(ValueError):
            parse_safe_xml(xxe_doctype)

        xxe_entity_lower = b'<!entity lol "lol"><rss/>'
        with self.assertRaises(ValueError):
            parse_safe_xml(xxe_entity_lower)

        # UTF-16 encoded DOCTYPE must also be rejected at expat parser level
        xxe_utf16 = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY x "y">]><rss><channel/></rss>'.encode("utf-16")
        with self.assertRaises(ValueError):
            parse_safe_xml(xxe_utf16)

        # Oversize XML payload rejected
        oversize = b"<rss>" + (b"a" * (MAX_RESPONSE_BYTES + 10)) + b"</rss>"
        with self.assertRaises(ValueError):
            parse_safe_xml(oversize)

        # Truncated RSS prefix trims cleanly to last complete </item>
        trunc = b'<rss><channel><item><title>First</title><enclosure url="https://ex.org/1.mp3"/></item><item><title>Half'
        repaired = _close_truncated_rss(trunc)
        repaired_items = parse_rss_feed(repaired, feed)
        self.assertEqual(len(repaired_items), 1)
        self.assertEqual(repaired_items[0].title, "First")

    def test_rss_provider_smart_feed_selection_and_caching(self) -> None:
        prov = PublicRadioRssProvider()
        self.assertEqual(len(CURATED_RSS_FEEDS), 16)

        fr_feeds = prov.select_feeds(TopicSearchQuery(query="Europe", language="fr"))
        self.assertEqual(len(fr_feeds), 1)
        self.assertEqual(fr_feeds[0].canonical_broadcaster, "Radio France")

        bbc_feeds = prov.select_feeds(TopicSearchQuery(query="science", broadcaster="BBC"))
        self.assertEqual(len(bbc_feeds), 2)
        self.assertTrue(all(f.canonical_broadcaster == "BBC" for f in bbc_feeds))

        # Per-feed cache avoids redundant fetches
        sample_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>BBC Global News</title>
        <item><title>Global Science Breakthrough</title><description>New space discovery</description>
        <enclosure url="https://downloads.bbc.co.uk/ep1.mp3" type="audio/mpeg"/></item></channel></rss>"""
        with mock.patch("radio.topic_search._https_fetch", return_value=sample_rss) as mock_fetch:
            hits1, errs1 = prov.search_with_errors(TopicSearchQuery(query="Science", broadcaster="BBC"))
            hits2, errs2 = prov.search_with_errors(TopicSearchQuery(query="discovery", broadcaster="BBC"))
            self.assertEqual(errs1, [])
            self.assertEqual(errs2, [])
            self.assertEqual(len(hits1), 2)  # 2 BBC feeds returning the mocked RSS
            self.assertEqual(len(hits2), 2)
            # Only 2 network fetches total (second search served completely from 15-min feed cache)
            self.assertEqual(mock_fetch.call_count, 2)

    def test_itunes_podcast_parser_and_country_mapping(self) -> None:
        payload = {
            "resultCount": 2,
            "results": [
                {
                    "trackId": 998877,
                    "trackName": "Quantum Computing Explained",
                    "collectionName": "Science Weekly",
                    "episodeUrl": "https://cdn.megaphone.fm/ep99.mp3",
                    "releaseDate": "2026-11-25T12:00:00Z",
                    "trackTimeMillis": 2400000,
                    "shortDescription": "<i>Deep dive</i> into qubits.",
                    "artworkUrl160": "https://is1-ssl.mzstatic.com/art160.jpg",
                    "trackViewUrl": "https://podcasts.apple.com/gb/podcast/id1?i=998877",
                },
                {
                    "trackId": 111,
                    "trackName": "Bad HTTP Episode",
                    "episodeUrl": "http://example.org/not-https.mp3",
                },
            ],
        }
        prov = ItunesPodcastProvider()
        items = prov.parse_response(payload, language="en")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "itunes-998877")
        self.assertEqual(items[0].broadcaster, "Podcasts")
        self.assertEqual(items[0].show_title, "Science Weekly")
        self.assertEqual(items[0].duration_sec, 2400)
        self.assertEqual(items[0].summary, "Deep dive into qubits.")
        self.assertEqual(items[0].language, "en")

        with mock.patch("radio.topic_search._https_fetch", return_value=json.dumps(payload).encode()) as mf:
            prov.search(TopicSearchQuery(query="quantum", language="fr"))
            called_url = mf.call_args[0][0]
            self.assertIn("country=FR", called_url)
            self.assertIn("entity=podcastEpisode", called_url)


class _StubProvider(TopicSearchProvider):
    def __init__(
        self,
        pid: str,
        label: str,
        langs: set[str],
        bcs: set[str],
        items: list[AudioContribution] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.provider_id = pid
        self.label = label
        self.supported_languages = frozenset(langs)
        self.supported_broadcasters = frozenset(bcs)
        self._items = list(items or [])
        self._error = error
        self.calls = 0

    def search(self, query: TopicSearchQuery) -> list[AudioContribution]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return list(self._items)


class TestTopicSearchAggregator(unittest.TestCase):
    def test_dedup_filter_sort_cache_and_partial_errors(self) -> None:
        c_old = _sample_contribution(
            cid="a1",
            title="Klima Report Spezial",
            broadcaster="ARD · WDR 5",
            published_at="2026-10-01T10:00:00Z",
            audio_url="https://cdn.example.org/shared.mp3",
            language="de",
            provider_id="ard_audiothek",
        )
        c_dup_url = _sample_contribution(
            cid="a2",
            title="Duplicate URL copy",
            broadcaster="Dlf",
            published_at="2026-11-28T10:00:00Z",
            audio_url="https://cdn.example.org/shared.mp3",
            language="de",
            provider_id="public_radio_rss",
        )
        c_new = _sample_contribution(
            cid="b1",
            title="Europe Klima Debate",
            broadcaster="BBC",
            published_at="2026-11-29T12:00:00Z",
            audio_url="https://cdn.bbc.co.uk/klima-debate.mp3",
            language="en",
            provider_id="public_radio_rss",
        )

        p_ok = _StubProvider("p1", "ARD", {"de", "en"}, {"ARD", "Dlf", "BBC"}, items=[c_old, c_dup_url, c_new])
        p_geo = _StubProvider(
            "p2",
            "GeoBlocked",
            {"de", "en"},
            {"ARD", "BBC"},
            error=ProviderFetchError("BBC", "geo_blocked", "HTTP 451"),
        )
        p_timeout = _StubProvider(
            "p3",
            "SlowProv",
            {"de", "en"},
            {"ARD", "BBC"},
            error=ProviderFetchError("NPR", "timeout", "Timed out"),
        )

        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "topic_cache.json"
            agg = TopicSearchAggregator(providers=[p_ok, p_geo, p_timeout], cache_path=cache_path)

            res = agg.search(TopicSearchQuery(query="Klima", sort_mode="newest"))
            self.assertFalse(res.from_cache)
            # Deduplicated c_dup_url; sorted newest first (c_new then c_old)
            self.assertEqual([c.id for c in res.items], ["b1", "a1"])
            # Non-fatal errors collected with geo-block and timeout distinctions
            self.assertEqual(len(res.errors), 2)
            self.assertTrue(any("geo-blocked" in e.lower() for e in res.errors))
            self.assertTrue(any("timed out" in e.lower() for e in res.errors))

            # Cache file written with 0o600 permissions
            self.assertEqual(stat.S_IMODE(os.lstat(cache_path).st_mode), 0o600)

            # Second identical query hits cache (provider not called again)
            res_cached = agg.search(TopicSearchQuery(query="Klima", sort_mode="newest"))
            self.assertTrue(res_cached.from_cache)
            self.assertEqual([c.id for c in res_cached.items], ["b1", "a1"])
            self.assertEqual(p_ok.calls, 1)

            # Language filter narrows results cleanly
            res_de = agg.search(TopicSearchQuery(query="Klima", language="de"))
            self.assertEqual([c.id for c in res_de.items], ["a1"])

            # Fresh aggregator loads disk cache cleanly; symlinked cache rejected via O_NOFOLLOW
            agg2 = TopicSearchAggregator(providers=[p_ok], cache_path=cache_path)
            res_disk = agg2.search(TopicSearchQuery(query="Klima", sort_mode="newest"))
            self.assertTrue(res_disk.from_cache)
            self.assertEqual(len(res_disk.items), 2)

            sym_path = Path(td) / "symlink_cache.json"
            sym_path.symlink_to(cache_path)
            agg_sym = TopicSearchAggregator(providers=[p_ok], cache_path=sym_path)
            self.assertEqual(agg_sym._query_cache, {})

    def test_relevance_scoring_prefers_title_match(self) -> None:
        in_title = _sample_contribution(cid="t", title="Künstliche Intelligenz heute", summary="Allgemein")
        in_summary = _sample_contribution(cid="s", title="Nachrichten am Abend", summary="Heute über Künstliche Intelligenz")
        no_match = _sample_contribution(cid="n", title="Sport", summary="Fußball")
        self.assertGreater(
            score_contribution_relevance(in_title, "Künstliche Intelligenz"),
            score_contribution_relevance(in_summary, "Künstliche Intelligenz"),
        )
        self.assertEqual(score_contribution_relevance(no_match, "Künstliche Intelligenz"), 0.0)


class TestTopicQueueStore(unittest.TestCase):
    def test_persistence_dedup_next_after_cap_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            qpath = Path(td) / "topic_queue.json"
            store = TopicQueueStore(path=qpath, max_items=3)

            c1 = _sample_contribution(cid="q1", audio_url="https://cdn.example.org/1.mp3")
            c2 = _sample_contribution(cid="q2", audio_url="https://cdn.example.org/2.mp3")
            c3 = _sample_contribution(cid="q3", audio_url="https://cdn.example.org/3.mp3")
            c4 = _sample_contribution(cid="q4", audio_url="https://cdn.example.org/4.mp3")

            self.assertTrue(store.add(c1))
            self.assertFalse(store.add(c1))  # duplicate rejected
            self.assertTrue(store.add(c2))
            self.assertTrue(store.add(c3))
            self.assertEqual(stat.S_IMODE(os.lstat(qpath).st_mode), 0o600)

            self.assertTrue(store.contains("q2"))
            self.assertEqual(store.next_after("q1"), c2)
            self.assertEqual(store.next_after("q2"), c3)
            self.assertIsNone(store.next_after("q3"))
            self.assertIsNone(store.next_after("missing"))

            # Cap at max_items=3 evicts oldest when adding 4th
            self.assertTrue(store.add(c4))
            self.assertEqual([c.id for c in store.items], ["q2", "q3", "q4"])

            # Reload from disk
            reloaded = TopicQueueStore(path=qpath, max_items=3)
            self.assertEqual([c.id for c in reloaded.items], ["q2", "q3", "q4"])

            # Remove & clear
            removed = reloaded.remove("q3")
            self.assertEqual(removed, c3)
            self.assertEqual(reloaded.next_after("q2"), c4)
            reloaded.clear()
            self.assertEqual(reloaded.items, [])


class TestMpvOnDemandAndMpris(unittest.TestCase):
    def test_mpv_on_demand_seek_pause_and_eof_callback(self) -> None:
        eof_events: list[AudioContribution | None] = []
        player = MpvPlayer(on_eof=lambda c: eof_events.append(c))
        try:
            contrib = _sample_contribution(cid="od-1", duration_sec=600)
            sent: list[list] = []

            class _FakeSock:
                def sendall(self, data: bytes) -> None:
                    sent.append(json.loads(data.decode("utf-8"))["command"])

                def close(self) -> None:
                    pass

            class _FakeProc:
                def poll(self):
                    return None

                def terminate(self):
                    pass

                def wait(self, timeout=None):
                    pass

            # Prepare on-demand playing state without spawning real mpv
            with player._lock:
                player._sock = _FakeSock()  # type: ignore[assignment]
                player._proc = _FakeProc()  # type: ignore[assignment]
                player._station = contrib.to_station()
                player._contribution = contrib
                player._is_on_demand = True
                player._file_loaded = True
                player._duration_sec = 600.0
                player._position_sec = 0.0
                player._want_playing = True
                player._status = "playing"

            # time-pos & duration updates
            player._handle_ipc_line(json.dumps({"event": "property-change", "name": "duration", "data": 612.4}).encode())
            player._handle_ipc_line(json.dumps({"event": "property-change", "name": "time-pos", "data": 42.3}).encode())
            snap = player.snapshot()
            self.assertTrue(snap.is_on_demand)
            self.assertAlmostEqual(snap.duration_sec, 612.4)
            self.assertAlmostEqual(snap.position_sec, 42.3)

            # Seek absolute & relative
            self.assertTrue(player.seek(120.0))
            self.assertTrue(player.seek_relative(15.0))
            self.assertFalse(player.seek(float("nan")))
            self.assertIn(["seek", 120.0, "absolute"], sent)
            self.assertIn(["seek", 15.0, "relative"], sent)
            self.assertAlmostEqual(player.snapshot().position_sec, 135.0)

            # Pause & resume in place for on-demand
            player.pause()
            self.assertEqual(player.snapshot().status, "paused")
            self.assertIn(["set_property", "pause", True], sent)
            player.resume()
            self.assertEqual(player.snapshot().status, "playing")
            self.assertIn(["set_property", "pause", False], sent)

            # Premature network drop reported as EOF well short of duration reconnects instead of advancing
            player._handle_ipc_line(json.dumps({"event": "end-file", "reason": "eof"}).encode())
            self.assertEqual(eof_events, [])
            self.assertEqual(player.snapshot().status, "buffering")
            self.assertIsNotNone(player._reconnect_timer)
            self.assertAlmostEqual(player._resume_start_sec, 135.0)

            # True EOF near end of duration stops cleanly without reconnecting and invokes on_eof
            with player._lock:
                player._cancel_timers_locked()
                player._file_loaded = True
                player._want_playing = True
                player._status = "playing"
                player._position_sec = 610.0
            player._handle_ipc_line(json.dumps({"event": "end-file", "reason": "eof"}).encode())
            snap_eof = player.snapshot()
            self.assertEqual(snap_eof.status, "stopped")
            self.assertIsNone(player._reconnect_timer)
            self.assertEqual(eof_events, [contrib])

            # Seek while stopped is rejected
            self.assertFalse(player.seek(50.0))
            self.assertFalse(player.seek_relative(15.0))
        finally:
            player.dispose()

    def test_mpv_play_contribution_blocks_unsafe_url(self) -> None:
        player = MpvPlayer()
        try:
            bad = AudioContribution(
                id="bad",
                title="Bad",
                broadcaster="Test",
                audio_url="file:///etc/passwd",
            )
            player.play_contribution(bad)
            snap = player.snapshot()
            self.assertEqual(snap.status, "error")
            self.assertIn("unsafe", snap.error_message.lower())
            self.assertIsNone(player._proc)
        finally:
            player.dispose()

    def test_mpris_on_demand_metadata_and_can_seek(self) -> None:
        class _FakeVariant:
            def __init__(self, sig: str, value) -> None:
                self.sig = sig
                self.value = value

            @classmethod
            def _unpack_val(cls, val):
                if isinstance(val, cls):
                    return cls._unpack_val(val.value)
                if isinstance(val, dict):
                    return {k: cls._unpack_val(v) for k, v in val.items()}
                return val

            def unpack(self):
                return self._unpack_val(self.value)

        class _FakeGLib:
            Variant = _FakeVariant

        seek_calls: list[tuple[str, float]] = []
        with mock.patch.object(MprisService, "_start", lambda _self: None):
            svc = MprisService(
                on_play=lambda: None,
                on_pause=lambda: None,
                on_play_pause=lambda: None,
                on_stop=lambda: None,
                on_next=lambda: None,
                on_previous=lambda: None,
                on_volume=lambda _v: None,
                on_raise=lambda: None,
                on_quit=lambda: None,
                on_seek=lambda s: seek_calls.append(("abs", s)),
                on_seek_relative=lambda d: seek_calls.append(("rel", d)),
            )
        svc._glib = _FakeGLib
        contrib = _sample_contribution(cid="mpris-1", duration_sec=300)
        svc.update(
            PlaybackSnapshot(
                status="playing",
                station=contrib.to_station(),
                is_on_demand=True,
                position_sec=42.5,
                duration_sec=300.0,
                contribution=contrib,
            )
        )
        self.assertTrue(svc._on_get_property(None, None, OBJECT_PATH, IFACE_PLAYER, "CanSeek").unpack())
        self.assertEqual(svc._on_get_property(None, None, OBJECT_PATH, IFACE_PLAYER, "Position").unpack(), 42_500_000)
        inv = mock.Mock()
        svc._on_method_call(None, None, OBJECT_PATH, IFACE_PLAYER, "Seek", _FakeVariant("(x)", (15_000_000,)), inv)
        svc._on_method_call(
            None,
            None,
            OBJECT_PATH,
            IFACE_PLAYER,
            "SetPosition",
            _FakeVariant("(ox)", ("/org/omarchy/earthradiomap/topic/mpris_1", 90_000_000)),
            inv,
        )
        self.assertEqual(seek_calls, [("rel", 15.0), ("abs", 90.0)])
        meta = svc._build_metadata().unpack()
        self.assertEqual(meta["xesam:title"], contrib.title)
        self.assertEqual(meta["xesam:artist"], [contrib.broadcaster])
        self.assertEqual(meta["xesam:album"], contrib.show_title)
        self.assertEqual(meta["mpris:length"], 300_000_000)
        self.assertEqual(meta["mpris:artUrl"], contrib.cover_url)


if __name__ == "__main__":
    unittest.main()
