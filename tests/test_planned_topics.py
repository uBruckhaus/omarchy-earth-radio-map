from __future__ import annotations

import datetime as dt
import unittest

from radio.ask_ai import parse_ai_response
from radio.planned_topics import matches_planned_podcast_item, sort_planned_podcast_items
from radio.podcasts import PlannedPodcastItem, PodcastClient


class PlannedTopicsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()

    def test_parse_feed_extracts_live_scheduled_and_trailer(self) -> None:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
  xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
  xmlns:p="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>Tech Weekly</title>
    <link>https://example.com/show</link>
    <language>en-US</language>
    <p:liveItem status="pending" start="2026-12-25T18:00:00Z" end="2026-12-25T19:00:00Z">
      <title>Live AI Panel</title>
      <description>Upcoming live stream</description>
      <guid>live-1</guid>
      <p:contentLink href="https://example.com/live">Watch</p:contentLink>
    </p:liveItem>
    <p:liveItem status="ended" start="2026-12-20T18:00:00Z" end="2026-12-20T19:00:00Z">
      <title>Ended Live</title>
      <guid>live-ended</guid>
    </p:liveItem>
    <item>
      <title>Future AI Episode</title>
      <description>Scheduled episode</description>
      <pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate>
      <guid>sched-1</guid>
    </item>
    <item>
      <title>Season Trailer: AI</title>
      <pubDate>Tue, 22 Dec 2026 10:00:00 GMT</pubDate>
      <itunes:episodeType>trailer</itunes:episodeType>
      <enclosure url="https://cdn.example.com/trailer.mp3" type="audio/mpeg" />
      <guid>trailer-1</guid>
    </item>
    <item>
      <title>Past Episode</title>
      <pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate>
      <enclosure url="https://cdn.example.com/ep1.mp3" type="audio/mpeg" />
      <guid>ep-1</guid>
    </item>
  </channel>
</rss>"""
        res = PodcastClient.parse_feed(xml, "https://example.com/feed.xml", now=self.now)
        self.assertEqual([e.title for e in res.episodes], ["Season Trailer: AI", "Past Episode"])
        self.assertEqual(len(res.planned_items), 3)

        by_kind = {p.kind: p for p in res.planned_items}
        self.assertIn("pending", by_kind)
        self.assertEqual(by_kind["pending"].title, "Live AI Panel")
        self.assertFalse(by_kind["pending"].has_playable_audio)
        self.assertEqual(by_kind["pending"].web_url, "https://example.com/live")

        self.assertIn("scheduled", by_kind)
        self.assertEqual(by_kind["scheduled"].title, "Future AI Episode")

        self.assertIn("trailer", by_kind)
        self.assertTrue(by_kind["trailer"].has_playable_audio)

    def test_matches_and_sorts_planned_items(self) -> None:
        fresh = PlannedPodcastItem(
            id="t1",
            kind="trailer",
            title="Climate Preview",
            show_title="Earth",
            feed_url="https://example.com/f.xml",
            scheduled_at="2026-12-20T10:00:00Z",
            language="en",
        )
        old = PlannedPodcastItem(
            id="t2",
            kind="trailer",
            title="Climate Old",
            show_title="Earth",
            feed_url="https://example.com/f.xml",
            scheduled_at="2026-10-01T10:00:00Z",
            language="en",
        )
        live = PlannedPodcastItem(
            id="l1",
            kind="live",
            title="Climate Live",
            show_title="Earth",
            feed_url="https://example.com/f.xml",
            scheduled_at="2026-12-24T12:00:00Z",
            language="en",
        )
        self.assertTrue(matches_planned_podcast_item(fresh, ["climate"], now=self.now))
        self.assertFalse(matches_planned_podcast_item(old, ["climate"], now=self.now))
        self.assertFalse(matches_planned_podcast_item(fresh, ["climate"], language="de", now=self.now))
        self.assertEqual([x.id for x in sort_planned_podcast_items([fresh, live])], ["l1", "t1"])

    def test_ask_ai_parses_planned_boolean_strictly(self) -> None:
        raw = """Answer text.
```json
{
  "topic_searches": [
    {"label": "On demand", "query": "KI", "language": "de", "broadcaster": "Dlf", "planned": false},
    {"label": "Planned", "query": "KI", "language": "de", "broadcaster": "Dlf", "planned": true},
    {"label": "String bool", "query": "Climate", "planned": "true"}
  ]
}
```"""
        ans = parse_ai_response(raw)
        self.assertEqual(len(ans.topic_searches), 3)
        self.assertFalse(ans.topic_searches[0].planned)
        self.assertTrue(ans.topic_searches[1].planned)
        self.assertFalse(ans.topic_searches[2].planned)


if __name__ == "__main__":
    unittest.main()
