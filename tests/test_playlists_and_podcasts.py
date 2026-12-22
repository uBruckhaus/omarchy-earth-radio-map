"""Tests for unified playlists, Apple Podcasts URL resolution, and Spotify podcasts/queue."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio.playlists import AudioPlaylistStore
from radio.podcasts import PodcastClient, parse_apple_podcast_url
from radio.streaming import (
    SPOTIFY_SCOPES,
    SpotifyClient,
    StreamingAuthStore,
    StreamingItem,
    VALID_KINDS,
    extract_spotify_id,
)
from radio.topic_search import AudioContribution


class PlaylistStoreTests(unittest.TestCase):
    def test_mixed_playlist_crud_dedupe_move_undo_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "playlists.json"
            store = AudioPlaylistStore(path, clock_sec=lambda: 1766000000)
            pl = store.create_playlist("  Morning   Mix\x00 ")
            self.assertIsNotNone(pl)
            assert pl is not None
            self.assertEqual(pl.name, "Morning Mix")

            ep = AudioContribution(
                id="ep1",
                title="Episode 1",
                broadcaster="Show",
                show_title="Show",
                duration_sec=1200,
                audio_url="https://cdn.example.org/ep1.mp3",
                provider_id="podcast_rss",
            )
            sp_track = StreamingItem(
                id="trk1",
                provider="spotify",
                kind="track",
                title="Sunrise",
                subtitle="Artist",
                uri="spotify:track:trk1",
                duration_sec=200,
            )
            sp_ep = StreamingItem(
                id="spep1",
                provider="spotify",
                kind="episode",
                title="Tech Talk",
                subtitle="Show",
                uri="spotify:episode:spep1",
                duration_sec=900,
            )

            self.assertTrue(store.add_podcast_episode(pl.id, ep))
            self.assertFalse(store.add_podcast_episode(pl.id, ep))
            self.assertTrue(store.add_streaming_item(pl.id, sp_track))
            self.assertFalse(store.add_streaming_item(pl.id, sp_track))
            self.assertTrue(store.add_streaming_item(pl.id, sp_ep))
            self.assertTrue(store.move_entry(pl.id, 0, 2))
            self.assertTrue(store.rename_playlist(pl.id, "Commute Mix"))

            reloaded = AudioPlaylistStore(path)
            reloaded.load()
            rpl = reloaded.by_id(pl.id)
            self.assertIsNotNone(rpl)
            assert rpl is not None
            self.assertEqual(rpl.name, "Commute Mix")
            self.assertEqual([e.title for e in rpl.items], ["Sunrise", "Tech Talk", "Episode 1"])
            self.assertEqual(rpl.items[1].streaming.kind, "episode")  # type: ignore[union-attr]

            # Remove + insert Undo
            removed = reloaded.remove_entry(pl.id, rpl.items[0].id)
            self.assertIsNotNone(removed)
            assert removed is not None
            self.assertEqual(len(reloaded.by_id(pl.id).items), 2)  # type: ignore[union-attr]
            self.assertTrue(reloaded.insert_entry(pl.id, removed[0], removed[1]))
            self.assertEqual(len(reloaded.by_id(pl.id).items), 3)  # type: ignore[union-attr]

            # Delete + restore Undo
            deleted = reloaded.delete_playlist(pl.id)
            self.assertIsNotNone(deleted)
            assert deleted is not None
            self.assertEqual(len(reloaded), 0)
            self.assertTrue(reloaded.restore_playlist(deleted[1], index=deleted[0]))
            self.assertEqual(len(reloaded), 1)


class ApplePodcastTests(unittest.TestCase):
    def test_parse_apple_podcast_url(self) -> None:
        ref = parse_apple_podcast_url(
            "https://podcasts.apple.com/de/podcast/minkorrekt/id644460619?i=1000678901234"
        )
        self.assertIsNotNone(ref)
        assert ref is not None
        self.assertEqual(ref.podcast_id, "644460619")
        self.assertEqual(ref.country_code, "de")
        self.assertEqual(ref.episode_id, "1000678901234")

        self.assertIsNone(parse_apple_podcast_url("http://podcasts.apple.com/us/podcast/id123456"))
        self.assertIsNone(parse_apple_podcast_url("https://evil.example/us/podcast/id123456"))
        self.assertIsNone(parse_apple_podcast_url("https://user:pass@podcasts.apple.com/us/podcast/id123456"))

    def test_resolve_apple_podcast_url_with_feed_and_fallback(self) -> None:
        def fake_fetch(url: str, **_kw):
            self.assertIn("itunes.apple.com/lookup", url)
            if "id=644460619" in url:
                return json.dumps({
                    "resultCount": 1,
                    "results": [{
                        "wrapperType": "track",
                        "kind": "podcast",
                        "collectionName": "Methodisch inkorrekt",
                        "artistName": "Nicolas & Reinhard",
                        "feedUrl": "https://minkorrekt.podigee.io/feed/mp3",
                        "trackCount": 320,
                    }],
                }).encode("utf-8")
            return json.dumps({
                "resultCount": 1,
                "results": [{
                    "wrapperType": "track",
                    "kind": "podcast",
                    "collectionName": "Exclusive Show",
                    "collectionViewUrl": "https://podcasts.apple.com/us/podcast/id999888",
                }],
            }).encode("utf-8")

        client = PodcastClient(fetcher=fake_fetch)
        res = client.resolve_apple_podcast_url("https://podcasts.apple.com/de/podcast/minkorrekt/id644460619")
        self.assertIsNotNone(res.show)
        assert res.show is not None
        self.assertEqual(res.show.feed_url, "https://minkorrekt.podigee.io/feed/mp3")

        fallback = client.resolve_apple_podcast_url("https://podcasts.apple.com/us/podcast/id999888")
        self.assertIsNone(fallback.show)
        self.assertEqual(fallback.web_fallback_url, "https://podcasts.apple.com/us/podcast/id999888")


class SpotifyPodcastTests(unittest.TestCase):
    def test_scopes_kinds_and_extract_id(self) -> None:
        self.assertIn("episode", VALID_KINDS)
        self.assertIn("user-read-playback-position", SPOTIFY_SCOPES)
        self.assertEqual(
            extract_spotify_id("spotify:show:4rOoJ6Egrf8K2IrywzwOMk"),
            "4rOoJ6Egrf8K2IrywzwOMk",
        )
        self.assertEqual(
            extract_spotify_id("https://open.spotify.com/show/4rOoJ6Egrf8K2IrywzwOMk?si=abc"),
            "4rOoJ6Egrf8K2IrywzwOMk",
        )

    def test_search_saved_episodes_show_episodes_and_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth = StreamingAuthStore(Path(tmp) / "auth.json")
            auth.set_spotify(
                client_id="cid",
                access_token="tok",
                refresh_token="rtok",
                expires_at=4102444800,
            )
            client = SpotifyClient(auth)
            seen: list[tuple[str, str]] = []

            def fake_api(path: str, *, method: str = "GET", payload=None):
                seen.append((method, path))
                if path.startswith("search?"):
                    return 200, {
                        "tracks": {"items": []},
                        "playlists": {"items": []},
                        "albums": {"items": []},
                        "shows": {"items": []},
                        "episodes": {
                            "items": [{
                                "id": "ep1",
                                "uri": "spotify:episode:ep1",
                                "name": "AI Deep Dive",
                                "duration_ms": 1800000,
                                "release_date": "2026-12-01",
                                "show": {"name": "Tech Pod"},
                                "resume_point": {"resume_position_ms": 65000, "fully_played": False},
                            }],
                        },
                    }
                if path.startswith("me/episodes?"):
                    return 200, {
                        "items": [{
                            "episode": {
                                "id": "saved1",
                                "uri": "spotify:episode:saved1",
                                "name": "Saved Ep",
                                "duration_ms": 600000,
                                "show": {"name": "Science"},
                            },
                        }],
                    }
                if path.startswith("shows/show123/episodes?"):
                    return 200, {
                        "items": [{
                            "id": "sh1",
                            "uri": "spotify:episode:sh1",
                            "name": "Show Ep 1",
                            "duration_ms": 900000,
                        }],
                    }
                if path.startswith("me/player/queue?") and method == "POST":
                    return 204, None
                return 404, None

            with mock.patch.object(client, "_api", side_effect=fake_api):
                found = client.search("AI")
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0].kind, "episode")
                self.assertIn("01:05", found[0].subtitle)
                self.assertIn("episode", seen[0][1])

                saved = client.get_saved_episodes()
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0].uri, "spotify:episode:saved1")

                show_eps = client.get_show_episodes("spotify:show:show123", show_name="My Show")
                self.assertEqual(len(show_eps), 1)
                self.assertEqual(show_eps[0].subtitle, "My Show")

                self.assertTrue(client.add_to_queue("spotify:episode:saved1"))
                self.assertFalse(client.add_to_queue("spotify:show:show123"))


class AskAiPlaylistTests(unittest.TestCase):
    def test_parse_and_prompt_playlists(self) -> None:
        from radio.ask_ai import ASK_CATEGORIES, build_prompt, parse_ai_response

        self.assertIn("playlists", ASK_CATEGORIES)
        raw = """Plan ready.

```json
{
  "playlist_actions": [
    {
      "action": "create",
      "label": "Create Mix",
      "name": "Morning Mix",
      "podcast_queries": ["space news", "https://evil.example/rss"],
      "streaming_queries": ["jazz"]
    },
    {
      "action": "reorder",
      "target_playlist": "Morning Mix",
      "order": "podcasts_first"
    },
    {
      "action": "rename",
      "target_playlist": "Morning Mix",
      "new_name": "https://evil.example/x"
    }
  ]
}
```
"""
        ans = parse_ai_response(raw)
        self.assertEqual(len(ans.playlist_actions), 2)
        self.assertEqual(ans.playlist_actions[0].podcast_queries, ("space news",))
        self.assertEqual(ans.playlist_actions[1].order, "podcasts_first")

        ctx = {
            "include_private_playlists": True,
            "playlists": [{"name": "Evening Mix", "count": 2, "items": ["Drift", "Science"]}],
            "streaming_favorites": [{"title": "Lofi", "provider": "spotify", "kind": "playlist"}],
        }
        p_with = build_prompt("playlists", "Sort my playlist", context=ctx)
        self.assertIn("Evening Mix", p_with)
        self.assertIn("Drift", p_with)

        p_no_consent = build_prompt("playlists", "Sort my playlist", context={**ctx, "include_private_playlists": False})
        self.assertNotIn("Evening Mix", p_no_consent)

        p_typed = build_prompt("playlists", "Sort my playlist", context=ctx, typed_only=True)
        self.assertNotIn("Evening Mix", p_typed)
        self.assertNotIn("Drift", p_typed)

    def test_sort_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AudioPlaylistStore(Path(tmp) / "pl.json")
            pl = store.create_playlist("Mix")
            assert pl is not None
            store.add_streaming_item(
                pl.id,
                StreamingItem(
                    id="s1",
                    provider="spotify",
                    kind="track",
                    title="Short",
                    uri="spotify:track:s1",
                    duration_sec=120,
                ),
            )
            store.add_podcast_episode(
                pl.id,
                AudioContribution(
                    id="e1",
                    title="Long Pod",
                    broadcaster="Show",
                    audio_url="https://cdn.example.org/e1.mp3",
                    duration_sec=1200,
                    provider_id="podcast_rss",
                ),
            )
            prev = store.sort_entries(pl.id, "podcasts_first")
            self.assertIsNotNone(prev)
            self.assertEqual([e.title for e in store.by_id(pl.id).items], ["Long Pod", "Short"])  # type: ignore[union-attr]
            store.sort_entries(pl.id, "shortest_first")
            self.assertEqual([e.title for e in store.by_id(pl.id).items], ["Short", "Long Pod"])  # type: ignore[union-attr]


class PlayerAppearanceSettingsTests(unittest.TestCase):
    def test_validates_player_skin_corners_and_colorful_backgrounds(self) -> None:
        import corners
        from radio.stores import (
            SettingsStore,
            VALID_WIDGET_BACKGROUNDS,
            VALID_WIDGET_BG_COLORS,
            VALID_WIDGET_CORNERS,
            VALID_WIDGET_SKINS,
        )

        self.assertIn("confetti_bubbles", VALID_WIDGET_BACKGROUNDS)
        self.assertIn("starfield_warp", VALID_WIDGET_BACKGROUNDS)
        self.assertIn("prism_bars", VALID_WIDGET_BACKGROUNDS)
        self.assertIn("rainbow", VALID_WIDGET_BG_COLORS)
        self.assertIn("pill", VALID_WIDGET_CORNERS)
        self.assertIn("disco", VALID_WIDGET_SKINS)
        self.assertEqual(corners.radius("pill", 8), 22)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "settings.json"
            p.write_text(json.dumps({
                "widget_skin": "disco",
                "widget_corners": "pill",
                "widget_background": "confetti_bubbles",
                "widget_background_color": "neon_pop",
            }), encoding="utf-8")
            store = SettingsStore(p)
            self.assertEqual(store.get("widget_skin"), "disco")
            self.assertEqual(store.get("widget_corners"), "pill")
            self.assertEqual(store.get("widget_background"), "confetti_bubbles")
            self.assertEqual(store.get("widget_background_color"), "neon_pop")


class PlaylistV2AndTrackSearchTests(unittest.TestCase):
    def test_v2_revisions_batch_ops_and_stale_undo(self) -> None:
        from radio.playlists import AudioPlaylistEntry

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pl_v2.json"
            path.write_text(
                json.dumps({
                    "version": 1,
                    "playlists": [{
                        "id": "pl_old",
                        "name": "Legacy",
                        "created_at": 100,
                        "updated_at": 100,
                        "items": [{
                            "id": "e1",
                            "kind": "streaming",
                            "added_at": 100,
                            "streaming": {
                                "id": "t1",
                                "provider": "spotify",
                                "kind": "track",
                                "title": "Zulu",
                                "subtitle": "Betsy",
                                "uri": "spotify:track:t1",
                                "duration_sec": 200,
                            },
                        }],
                    }],
                }),
                encoding="utf-8",
            )
            store = AudioPlaylistStore(path)
            store.load()
            self.assertEqual(store.store_revision, 0)
            self.assertEqual(store.by_id("pl_old").revision, 0)  # type: ignore[union-attr]

            e2 = AudioPlaylistEntry(
                id="e2",
                kind="streaming",
                added_at=200,
                streaming=StreamingItem(
                    id="t2",
                    provider="spotify",
                    kind="track",
                    title="Alpha",
                    subtitle="Aaron",
                    uri="spotify:track:t2",
                    duration_sec=180,
                ),
            )
            created = store.create_with_entries("Road Trip", [e2, e2])
            self.assertTrue(created.ok)
            self.assertEqual(created.affected_count, 1)
            self.assertEqual(created.skipped_duplicates, 1)
            self.assertEqual(store.store_revision, 1)
            pid = created.playlist_id
            assert pid is not None

            e3 = AudioPlaylistEntry(
                id="e3",
                kind="streaming",
                added_at=201,
                streaming=StreamingItem(
                    id="t3",
                    provider="spotify",
                    kind="track",
                    title="Beta",
                    subtitle="Clara",
                    uri="spotify:track:t3",
                    duration_sec=240,
                ),
            )
            appended = store.append_entries(pid, [e2, e3])
            self.assertTrue(appended.ok)
            self.assertEqual(appended.affected_count, 1)
            self.assertEqual(appended.skipped_duplicates, 1)

            s_title = store.sort_entries_checked(pid, "title_asc")
            self.assertTrue(s_title.ok)
            self.assertEqual(s_title.error_code, "unchanged")
            self.assertIsNone(s_title.undo_token)

            s_artist = store.sort_entries_checked(pid, "artist_asc")
            self.assertTrue(s_artist.ok)
            self.assertEqual([e.subtitle for e in store.by_id(pid).items], ["Aaron", "Clara"])  # type: ignore[union-attr]

            dup = store.duplicate_playlist(pid, "Road Trip Copy")
            self.assertTrue(dup.ok)
            assert dup.playlist_id is not None
            self.assertEqual(len(store.by_id(dup.playlist_id).items), 2)  # type: ignore[union-attr]

            r1 = store.rename_playlist_checked(pid, "Trip v2")
            r2 = store.rename_playlist_checked(pid, "Trip v3")
            self.assertTrue(r1.ok and r2.ok)
            assert r1.undo_token is not None and r2.undo_token is not None
            stale = store.undo(r1.undo_token)
            self.assertFalse(stale.ok)
            self.assertEqual(stale.error_code, "stale")
            self.assertEqual(store.by_id(pid).name, "Trip v3")  # type: ignore[union-attr]
            self.assertTrue(store.undo(r2.undo_token).ok)
            self.assertEqual(store.by_id(pid).name, "Trip v2")  # type: ignore[union-attr]

            cleared = store.clear_playlist(pid)
            self.assertTrue(cleared.ok)
            self.assertEqual(len(store.by_id(pid).items), 0)  # type: ignore[union-attr]
            assert cleared.undo_token is not None
            self.assertTrue(store.undo(cleared.undo_token).ok)
            self.assertEqual(len(store.by_id(pid).items), 2)  # type: ignore[union-attr]

            rm = store.remove_entries_by_ids(pid, {store.by_id(pid).items[0].id})  # type: ignore[union-attr]
            self.assertTrue(rm.ok)
            self.assertEqual(len(store.by_id(pid).items), 1)  # type: ignore[union-attr]

            disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(disk["version"], 2)
            self.assertGreater(disk["storeRevision"], 0)

            # Corrupt existing file must NOT be overwritten by a subsequent write
            path.write_text("{corrupt", encoding="utf-8")
            blocked = store.create_with_entries("Should Abort", ())
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.error_code, "read_failed")
            self.assertEqual(path.read_text(encoding="utf-8"), "{corrupt")

            # Capacity overflow must be reported via skipped_capacity
            cap_store = AudioPlaylistStore(Path(tmp) / "cap.json")
            cap_store._max_items = 2
            entries = [
                AudioPlaylistEntry(
                    id=f"ce{i}",
                    kind="streaming",
                    added_at=300 + i,
                    streaming=StreamingItem(
                        id=f"ct{i}",
                        provider="spotify",
                        kind="track",
                        title=f"Track {i}",
                        uri=f"spotify:track:ct{i}",
                    ),
                )
                for i in range(4)
            ]
            c_res = cap_store.create_with_entries("Cap Test", entries[:1])
            self.assertTrue(c_res.ok and c_res.playlist_id is not None)
            a_res = cap_store.append_entries(c_res.playlist_id, entries[1:])
            self.assertTrue(a_res.ok)
            self.assertEqual(a_res.affected_count, 1)
            self.assertEqual(a_res.skipped_capacity, 2)

            # Builder module imports cleanly (catches bad relative/top-level imports)
            import ui.playlist_builder_dialog as _pbd
            self.assertTrue(hasattr(_pbd, "PlaylistBuilderDialog"))

    def test_enhanced_playlist_action_parsing(self) -> None:
        from radio.ask_ai import parse_ai_response

        raw = """```json
{
  "playlist_actions": [
    {
      "action": "create",
      "name": "Evening Classics",
      "artists": ["Pink Floyd", "Queen", "https://evil.example/a"],
      "titles": ["Wish You Were Here"],
      "genres": ["classic rock"],
      "tracks": [{"title": "Time", "artist": "Pink Floyd"}],
      "providers": ["spotify", "apple_music", "nope"],
      "limit": 20
    },
    {"action": "reorder", "target_playlist": "Evening Classics", "from_index": 1, "to_index": 2},
    {"action": "reorder", "target_playlist": "Evening Classics", "order": "artist_asc", "from_index": 1, "to_index": 2},
    {"action": "reorder", "target_playlist": "Evening Classics", "from_index": 2},
    {"action": "add_items", "target_playlist": "Evening Classics", "artists": ["spotify:artist:1"]},
    {"action": "duplicate", "target_playlist": "Evening Classics", "new_name": "Weekend"},
    {"action": "clear", "target_playlist": "Evening Classics"},
    {"action": "play", "target_playlist": "Weekend"}
  ]
}
```"""
        ans = parse_ai_response(raw)
        self.assertEqual(
            [a.action for a in ans.playlist_actions],
            ["create", "reorder", "add_items", "duplicate", "clear", "play"],
        )
        c = ans.playlist_actions[0]
        self.assertEqual(c.artists, ("Pink Floyd", "Queen"))
        self.assertEqual(c.titles, ("Wish You Were Here",))
        self.assertEqual(c.genres, ("classic rock",))
        self.assertEqual(c.providers, ("spotify", "apple_music"))
        self.assertEqual(c.limit, 20)
        self.assertEqual(ans.playlist_actions[1].from_index, 1)
        self.assertEqual(ans.playlist_actions[1].to_index, 2)
        self.assertEqual(ans.playlist_actions[2].artists, ())

        raw2 = """```json
{
  "playlist_actions": [
    {"action": "send_to_spotify_queue", "target_playlist": "Weekend"},
    {"action": "undo"}
  ]
}
```"""
        ans2 = parse_ai_response(raw2)
        self.assertEqual([a.action for a in ans2.playlist_actions], ["send_to_spotify_queue", "undo"])

    def test_spotify_and_apple_track_search_and_auth_rollback(self) -> None:
        from radio.streaming import AppleMusicClient

        with tempfile.TemporaryDirectory() as tmp:
            auth = StreamingAuthStore(Path(tmp) / "auth.json")
            auth.set_spotify(client_id="cid", access_token="tok", refresh_token="rt", expires_at=4102444800)
            auth.set_apple_music(developer_token="dev-jwt", user_token="usr-secret")

            # Transactional rollback: failed disk write must not mutate in-memory state
            with mock.patch("radio.streaming.atomic_write_json", side_effect=OSError("disk full")):
                self.assertFalse(auth.set_apple_music(developer_token="bad-jwt", user_token=""))
            self.assertEqual(auth.get_apple_music()["developer_token"], "dev-jwt")

            sp = SpotifyClient(auth)
            sp_paths: list[str] = []

            def fake_sp_api(path: str, *, method: str = "GET", payload=None):
                sp_paths.append(path)
                if "artist%3A" in path:
                    return 200, {"tracks": {"items": []}}
                return 200, {
                    "tracks": {
                        "items": [{
                            "id": "fb1",
                            "uri": "spotify:track:fb1",
                            "name": "Time",
                            "duration_ms": 413000,
                            "artists": [{"name": "Pink Floyd"}],
                        }],
                    },
                }

            with mock.patch.object(sp, "_api", side_effect=fake_sp_api):
                found = sp.search_tracks(artist="Pink Floyd", title="Time", limit=50)
            self.assertEqual(len(found), 1)
            self.assertIn("limit=10", sp_paths[0])
            self.assertEqual(len(sp_paths), 2)

            am = AppleMusicClient(auth)
            am_calls: list[tuple[str, bool]] = []

            def fake_am_api(path: str, *, include_user_token: bool = True):
                am_calls.append((path, include_user_token))
                return 200, {
                    "results": {
                        "songs": {
                            "data": [{
                                "id": "am1",
                                "attributes": {
                                    "name": "Money",
                                    "artistName": "Pink Floyd",
                                    "url": "https://music.apple.com/de/album/money/am1",
                                    "durationInMillis": 382000,
                                },
                            }],
                        },
                    },
                }

            with mock.patch.object(am, "_api", side_effect=fake_am_api):
                res = am.search_tracks(artist="Pink Floyd", storefront="de", limit=25)
            self.assertEqual(len(res), 1)
            self.assertEqual(am_calls[0][1], False)
            self.assertIn("limit=10", am_calls[0][0])

            itunes_payload = json.dumps({
                "results": [{
                    "trackId": 777,
                    "trackName": "Us and Them",
                    "artistName": "Pink Floyd",
                    "trackViewUrl": "https://music.apple.com/at/album/us/777",
                    "trackTimeMillis": 462000,
                }],
            }).encode("utf-8")
            with mock.patch("radio.net.fetch", return_value=itunes_payload) as mf:
                pub = am.search_public_itunes_tracks(artist="Pink Floyd", storefront="at", limit=20)
            self.assertEqual(len(pub), 1)
            self.assertEqual(pub[0].provider, "apple_music")
            self.assertIn("attribute=artistTerm", mf.call_args.args[0])
            self.assertIn("limit=20", mf.call_args.args[0])
            self.assertIn("country=AT", mf.call_args.args[0])
            with mock.patch("radio.net.fetch", return_value=itunes_payload) as mf2:
                am.search_public_itunes_tracks(artist="Pink Floyd", storefront="at", limit=50)
            self.assertIn("limit=30", mf2.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
