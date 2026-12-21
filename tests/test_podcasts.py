"""Tests for hardened podcast discovery, RSS parsing, favorites, subscriptions, and resume progress."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401

from radio.podcasts import (  # noqa: E402
    PodcastClient,
    PodcastProgress,
    PodcastShow,
    PodcastStore,
    podcast_progress_key,
)
from radio.topic_search import AudioContribution  # noqa: E402


_SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Tech Briefing</title>
    <itunes:author>Tech Desk</itunes:author>
    <description>&lt;p&gt;Daily &lt;b&gt;tech&lt;/b&gt; news.&lt;/p&gt;</description>
    <item>
      <title>Episode 1: Audio Widgets</title>
      <guid>ep-1</guid>
      <enclosure url="https://cdn.example.org/ep1.mp3" type="audio/mpeg" />
      <itunes:duration>20:00</itunes:duration>
      <link>https://example.org/ep1</link>
      <description>Compact players and micro-animations.</description>
    </item>
    <item>
      <title>Unsafe HTTP Episode</title>
      <guid>ep-bad</guid>
      <enclosure url="http://insecure.example.org/bad.mp3" type="audio/mpeg" />
    </item>
    <item>
      <title>Local SSRF Episode</title>
      <guid>ep-ssrf</guid>
      <enclosure url="https://127.0.0.1/secret.mp3" type="audio/mpeg" />
    </item>
  </channel>
</rss>
"""


class TestPodcastStoreAndClient(unittest.TestCase):
    def test_store_persists_favorites_subscriptions_progress_with_0600(self) -> None:
        with tempfile.TemporaryDirectory(prefix="erm-pod-") as tmp:
            path = Path(tmp) / "podcasts.json"
            store = PodcastStore(path)
            show = PodcastShow(
                id=PodcastShow.id_for_feed("https://example.org/feed.xml"),
                title="Tech Briefing",
                feed_url="https://example.org/feed.xml",
                author="Tech Desk",
            )
            self.assertTrue(store.toggle_favorite(show))
            self.assertTrue(store.is_favorite(show.id))
            self.assertTrue(store.subscribe(show))
            self.assertTrue(store.is_subscribed(show.id))

            ep = AudioContribution(
                id="ep-1",
                title="Episode 1",
                broadcaster="Tech Desk",
                show_title="Tech Briefing",
                duration_sec=1200,
                audio_url="https://cdn.example.org/ep1.mp3",
                provider_id="podcast_rss",
            )
            self.assertTrue(store.record_progress(ep, 300.0, duration_sec=1200.0))
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            self.assertEqual(mode, 0o600)

            reloaded = PodcastStore(path)
            self.assertTrue(reloaded.is_favorite(show.id))
            self.assertTrue(reloaded.is_subscribed(show.id))
            prog = reloaded.progress_for(ep)
            self.assertIsNotNone(prog)
            assert prog is not None
            self.assertTrue(prog.can_resume)
            self.assertAlmostEqual(prog.fraction, 0.25, places=2)
            self.assertEqual(len(reloaded.resumable_entries()), 1)

            reloaded.mark_completed(ep, duration_sec=1200.0)
            self.assertEqual(reloaded.resumable_entries(), [])
            prog2 = reloaded.progress_for(ep)
            self.assertIsNotNone(prog2)
            assert prog2 is not None
            self.assertTrue(prog2.completed)

            # Toggle off favorite & unsubscribe
            self.assertFalse(reloaded.toggle_favorite(show))
            self.assertTrue(reloaded.unsubscribe(show.id))
            self.assertEqual(reloaded.favorites, [])
            self.assertEqual(reloaded.subscriptions, [])

    def test_hostile_json_and_urls_rejected(self) -> None:
        self.assertIsNone(PodcastShow.from_dict({"title": "Bad", "feed_url": "http://example.org/feed.xml"}))
        self.assertIsNone(PodcastShow.from_dict({"title": "SSRF", "feed_url": "https://127.0.0.1/feed.xml"}))
        inf_show = PodcastShow.from_dict({"title": "Inf", "feed_url": "https://example.org/f.xml", "episode_count": float("inf")})
        self.assertIsNotNone(inf_show)
        assert inf_show is not None
        self.assertEqual(inf_show.episode_count, 0)
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": True}))
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": -5}))
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": 10**400}))
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": "Infinity"}))
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": 10, "duration_sec": 10**400}))
        self.assertIsNone(PodcastProgress.from_dict({"key": "k", "position_sec": 10, "audio_url": "file:///etc/passwd"}))

        with tempfile.TemporaryDirectory(prefix="erm-pod-bad-") as tmp:
            path = Path(tmp) / "podcasts.json"
            path.write_text('{"favorites": "nope", "progress": [{"key": "x", "position_sec": "NaN"}, {"key": "y", "position_sec": 1e999}]}', encoding="utf-8")
            store = PodcastStore(path)
            self.assertEqual(store.favorites, [])
            self.assertEqual(store.resumable_entries(), [])
            ep = AudioContribution(
                id="ep-inf",
                title="Inf",
                broadcaster="B",
                audio_url="https://cdn.example.org/ep.mp3",
                provider_id="podcast_rss",
            )
            self.assertFalse(store.record_progress(ep, float("inf"), duration_sec=100.0))
            self.assertFalse(store.record_progress(ep, float("nan"), duration_sec=100.0))

    def test_exact_2mib_truncated_rss_parses_cleanly(self) -> None:
        header = b'<?xml version="1.0"?><rss version="2.0"><channel><title>Big</title>'
        item = b'<item><title>Ep</title><enclosure url="https://cdn.example.org/ep.mp3"/></item>'
        pad_len = (2 * 1024 * 1024) - len(header) - len(item)
        raw = header + (b" " * pad_len) + item
        self.assertEqual(len(raw), 2 * 1024 * 1024)
        res = PodcastClient.parse_feed(raw, "https://example.org/big.xml")
        self.assertEqual(len(res.episodes), 1)

    def test_rss_parse_strips_html_filters_unsafe_urls_and_blocks_xxe(self) -> None:
        res = PodcastClient.parse_feed(_SAMPLE_RSS, "https://example.org/feed.xml")
        self.assertEqual(res.show.title, "Tech Briefing")
        self.assertEqual(res.show.author, "Tech Desk")
        self.assertEqual(res.show.description, "Daily tech news.")
        self.assertEqual(len(res.episodes), 1)
        ep = res.episodes[0]
        self.assertEqual(ep.title, "Episode 1: Audio Widgets")
        self.assertEqual(ep.duration_sec, 1200)
        self.assertTrue(podcast_progress_key(ep).startswith("url-"))

        xxe = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel/></rss>'
        with self.assertRaises(ValueError):
            PodcastClient.parse_feed(xxe, "https://example.org/evil.xml")

    def test_client_caches_feed_and_searches_shows(self) -> None:
        calls = {"feed": 0}
        now = {"t": 100.0}

        def fake_fetch(url: str, **_kw) -> bytes:
            if "itunes.apple.com" in url:
                return json.dumps({
                    "results": [
                        {"collectionName": "Safe Show", "artistName": "Host", "feedUrl": "https://example.org/safe.xml", "trackCount": 42},
                        {"collectionName": "HTTP Show", "artistName": "Host", "feedUrl": "http://example.org/http.xml"},
                    ]
                }).encode("utf-8")
            calls["feed"] += 1
            return _SAMPLE_RSS

        client = PodcastClient(fetcher=fake_fetch, clock=lambda: now["t"])
        shows = client.search_shows("tech", language="en")
        self.assertEqual(len(shows), 1)
        self.assertEqual(shows[0].title, "Safe Show")

        r1 = client.load_feed("https://example.org/feed.xml")
        r2 = client.load_feed("https://example.org/feed.xml")
        self.assertFalse(r1.from_cache)
        self.assertTrue(r2.from_cache)
        self.assertEqual(calls["feed"], 1)

        with self.assertRaises(ValueError):
            client.load_feed("http://example.org/insecure.xml")


if __name__ == "__main__":
    unittest.main()
