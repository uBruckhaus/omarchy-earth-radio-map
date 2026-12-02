"""agy review round 2 (2026-12-02): regression tests, one class per finding."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import guides, programme  # noqa: E402
from radio.guides import GuideError, GuideUpdater  # noqa: E402
from radio.programme import (  # noqa: E402
    REGISTRY_PATH, GuideSource, Provider, ProgrammeService, Registry, public_host,
)
from radio.radio_browser import MAX_CATALOG_STATIONS, continent_countries, merge_continent  # noqa: E402
from radio.station import RadioStation  # noqa: E402

BUNDLED = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
DAY = dt.date(2026, 12, 3)


def _bbc_like(template: str, params: dict, hosts=("epg.example.org", "epg.example.orgp")) -> Registry:
    return Registry({"providers": {"p": {"type": "bbc_rms", "hosts": list(hosts), "url_template": template}},
                     "stations": [{"key": "s", "names": ["S"], "country": "GB", "provider": "p", "params": params}]})


class TemplateAndParamTest(unittest.TestCase):
    """#1: templates are checked structurally, params strictly, the final URL again."""

    def test_local_names_are_not_public_hosts(self):
        for host in ("nas.local", "radio.lan", "epg.internal", "box.home.arpa", "x.localhost"):
            self.assertFalse(public_host(host), host)
        reg = Registry({"providers": {"a": {"type": "azuracast", "hosts": [], "probe": {"stream_path_regex": "x"}}},
                        "stations": [{"key": "n", "names": ["N"], "country": "DE", "provider": "a",
                                      "params": {"host": "nas.local", "shortcode": "radio"}}]})
        self.assertEqual(reg.stations, [])
        self.assertIsNone(reg.azuracast_probe("https://nas.local/listen/radio/radio.mp3"))

    def test_tokens_only_in_path_or_query(self):
        reg = _bbc_like("https://epg.example.org{p}/api/{a-b}/{date_iso}",
                        {"p": ":8443", "a-b": "../../admin?x=1"})
        self.assertEqual(reg.providers, {})
        for bad in ("https://{host}/x/{date}", "https://epg.example.org/{a-b}/{date}", "https://epg.example.org/{x",
                    "https://epg.example.org/{date}#{x}"):
            self.assertEqual(_bbc_like(bad, {"x": "y"}).providers, {}, bad)
        ok = _bbc_like("https://epg.example.org/v2/{service}?d={date_iso}", {"service": "radio_4"})
        self.assertEqual([s.key for s in ok.stations], ["s"])

    def test_params_cannot_set_dates_or_leave_the_path(self):
        template = "https://epg.example.org/v2/{service}/{date_iso}"
        for params in ({"service": "s", "date_iso": "evil"}, {"service": "s", "date": "evil"},
                       {"service": "a:8443"}, {"service": ".."}, {"service": "a/b"}, {"service": "a?b"},
                       {"service": "a#b"}, {"service": "a%2fb"}, {"service": "x..y"}, {}):
            reg = _bbc_like(template, params)
            self.assertEqual(reg.stations, [], params)
        self.assertEqual([s.key for s in _bbc_like(template, {"service": "bbc_radio_fourfm"}).stations], ["s"])

    def test_station_urls_only_carry_the_date_token(self):
        def spi(pi_url: str) -> list[str]:
            reg = Registry({"providers": {"p": {"type": "spi", "hosts": ["epg.example.org"]}},
                            "stations": [{"key": "s", "names": ["S"], "country": "DE", "provider": "p",
                                          "params": {"pi_url": pi_url}}]})
            return [s.key for s in reg.stations]
        self.assertEqual(spi("https://epg.example.org/132/{date}_PI.xml"), ["s"])
        for bad in ("https://epg.example.org{date}/x", "https://epg.example.org/{other}_PI.xml",
                    "https://epg.example.org/{date_PI.xml"):
            self.assertEqual(spi(bad), [], bad)

    def test_dates_win_and_are_filled_once(self):
        prov = Provider("p", "bbc_rms", "P", ("epg.example.org",), "https://epg.example.org/{service}/{date_iso}",
                        "UTC", 6, 1)
        src = GuideSource("s", prov, {"service": "{date_iso}", "date_iso": "evil"})
        self.assertEqual(src.url_for(DAY), "https://epg.example.org/{date_iso}/2026-12-03")

    def test_fetch_file_rechecks_the_final_url(self):
        calls = []
        prov = Provider("p", "bbc_rms", "P", ("epg.example.org",), "https://epg.example.org:8443/{date_iso}",
                        "UTC", 6, 1)
        tmp = tempfile.mkdtemp(prefix="erm-r2-")
        self.addCleanup(shutil.rmtree, tmp, True)
        svc = ProgrammeService(Registry({}), Path(tmp) / "c.json", lambda url, **kw: calls.append(url) or b"{}")
        status, _items, err = svc.fetch_file(GuideSource("s", prov, {}), DAY)
        self.assertEqual((status, err, calls), ("error", "host not allowed", []))


def _install(folder: Path, cid: str, doc: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    data = json.dumps(doc).encode()
    (folder / f"{cid}.json").write_bytes(data)
    state = guides.load_state(folder)
    state["continents"][cid] = {"sha256": hashlib.sha256(data).hexdigest(), "updated_at": 1, "enabled": True,
                                "stations_updated_at": 0}
    guides.save_state(state, folder)


class ProviderIsolationTest(unittest.TestCase):
    """#2: an installed continent cannot change bundled or other continents' providers or the probe."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="erm-r2-")) / "guides"
        self.addCleanup(shutil.rmtree, self.folder.parent, True)

    def test_installed_provider_ids_are_namespaced(self):
        _install(self.folder, "oceania", {
            "continent": "oceania",
            "providers": {"bbc_rms": {"type": "bbc_rms", "hosts": ["other.example.org"],
                                      "url_template": "https://other.example.org/{service}/{date_iso}"},
                          "azuracast": {"type": "azuracast", "hosts": [], "probe": {"stream_path_regex": "^/listen/"}},
                          "unused": {"type": "spi", "hosts": ["epg.example.org"]}},
            "stations": [{"key": "oz", "names": ["Oz"], "country": "AU", "provider": "bbc_rms",
                          "params": {"service": "oz_one"}}]})
        raw = guides.effective_raw(BUNDLED, self.folder)
        self.assertEqual(raw["providers"]["bbc_rms"], BUNDLED["providers"]["bbc_rms"])
        self.assertEqual(raw["providers"]["azuracast"], BUNDLED["providers"]["azuracast"])
        self.assertIn("oceania__bbc_rms", raw["providers"])
        self.assertNotIn("oceania__unused", raw["providers"])
        self.assertNotIn("oceania__azuracast", raw["providers"])                 # not referenced
        reg = Registry(raw)
        bbc = next(s for s in reg.stations if s.provider == "bbc_rms")
        self.assertTrue(reg.source_for_key(bbc.key).url_for(DAY).startswith("https://rms.api.bbc.co.uk/"))
        oz = reg.source_for_key("oz")
        self.assertEqual((oz.provider.id, oz.provider.base_id), ("oceania__bbc_rms", "bbc_rms"))

    def test_downloaded_lists_never_carry_a_probe(self):
        doc = {"continent": "europe",
               "providers": {"az": {"type": "azuracast", "hosts": [], "probe": {"stream_path_regex": "^/(.+)"}}},
               "stations": [{"key": "a", "names": ["A"], "country": "FR", "provider": "az",
                             "params": {"host": "radio.example.org", "shortcode": "chill"}}]}
        clean, _problems = guides.validate_continent(doc, "europe")
        self.assertNotIn("probe", clean["providers"]["az"])
        self.assertEqual(guides.validate_continent({**doc, "providers": {"x__y": doc["providers"]["az"]}},
                                                   "europe")[0]["providers"], {})

    def test_probe_pattern_is_a_code_constant(self):
        for regex in ("^/listen/", "^/([^/]+)", "(a+)+$"):
            reg = Registry({"providers": {"azuracast": {"type": "azuracast", "hosts": [],
                                                        "probe": {"stream_path_regex": regex}}}})
            self.assertIsNone(reg.azuracast_probe("https://radio.example.org/stream/high.mp3"), regex)
            src = reg.azuracast_probe("https://radio.example.org/listen/chill/radio.mp3")
            self.assertEqual(src.params, {"host": "radio.example.org", "shortcode": "chill"})

    def test_namespaced_ard_keeps_its_source_line(self):
        raw = {"providers": {"europe__ard_spi": {"type": "spi", "label": "ARD", "hosts": ["dewdr.radiodns.ard.de"]}},
               "stations": [{"key": "wdr5", "names": ["WDR 5"], "country": "DE", "provider": "europe__ard_spi",
                             "params": {"pi_url": "https://dewdr.radiodns.ard.de/x/{date}_PI.xml"}}]}
        self.assertEqual(Registry(raw).source_for_key("wdr5").source_label, "ARD (WDR)")


class StateLockTest(unittest.TestCase):
    """#3: every state.json read-modify-write holds the updater's (re-entrant) lock."""

    def test_writers_wait_for_the_lock(self):
        tmp = Path(tempfile.mkdtemp(prefix="erm-r2-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        up = GuideUpdater(tmp)
        for call in (lambda: up.set_enabled("europe", False), lambda: up.mark_stations_updated("asia"),
                     lambda: up._record("africa", "a" * 64, 3)):
            with self.subTest(call=call):
                with up._lock:
                    t = threading.Thread(target=call)
                    t.start()
                    t.join(0.2)
                    self.assertTrue(t.is_alive())                   # blocked while the lock is held
                t.join(5)
                self.assertFalse(t.is_alive())
        with up._lock:                                              # re-entrant: update() -> _record()
            up._record("oceania", "b" * 64, 4)
        state = guides.load_state(tmp)
        self.assertFalse(state["continents"]["europe"]["enabled"])
        self.assertEqual(state["index_version"], 4)


def _st(uuid: str, cc: str, votes: int = 0, lon: float | None = None) -> RadioStation:
    d = {"stationuuid": uuid, "name": uuid, "url": f"https://s.example.org/{uuid}", "countrycode": cc, "votes": votes}
    if lon is not None:
        d.update({"geo_lat": 55.0, "geo_long": lon})
    s = RadioStation.from_api_dict(d)
    assert s is not None
    return s


class FairCapTest(unittest.TestCase):
    """#4: a full directory does not starve the next continent, never passes the cap, Russia splits."""

    def test_next_continent_gets_its_share(self):
        base = [_st(f"de{i}", "DE", i % 50) for i in range(MAX_CATALOG_STATIONS)]
        fresh = [_st(f"au{i}", "AU", 1) for i in range(300)]
        merged = merge_continent(base, fresh, "oceania")
        self.assertEqual(len(merged), MAX_CATALOG_STATIONS)
        self.assertEqual(sum(1 for s in merged if s.country_code == "AU"), 300)

    def test_total_never_passes_the_cap(self):
        base = [_st(f"de{i}", "DE") for i in range(80)] + [_st(f"us{i}", "US") for i in range(80)]
        merged = merge_continent(base, [_st(f"jp{i}", "JP") for i in range(80)], "asia", cap=90)
        self.assertEqual(len(merged), 90)
        counts = {cc: sum(1 for s in merged if s.country_code == cc) for cc in ("DE", "US", "JP")}
        self.assertEqual(counts, {"DE": 30, "US": 30, "JP": 30})
        europe_heavy = merge_continent(base, [_st("fr", "FR")], "europe", cap=50)
        self.assertEqual(len(europe_heavy), 50)

    def test_russia_belongs_to_both_updates(self):
        self.assertIn("RU", continent_countries("asia"))
        self.assertIn("RU", continent_countries("europe"))
        base = [_st("ru-west", "RU", lon=37.6), _st("ru-east", "RU", lon=82.9)]
        merged = merge_continent(base, [_st("ru-east2", "RU", lon=104.3), _st("ru-west2", "RU", lon=30.3)], "asia")
        self.assertEqual(sorted(s.uuid for s in merged), ["ru-east2", "ru-west"])


class IsolationTest(unittest.TestCase):
    """#5: no test touches the real config/cache; programme_ai uses the service's registry."""

    def test_xdg_dirs_point_into_the_test_root(self):
        root = os.environ.get("ERM_TEST_XDG_ROOT", "")
        self.assertTrue(root and not root.startswith(str(Path.home())))
        for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            self.assertTrue(os.environ[name].startswith(root), name)

    def test_every_test_module_imports_the_isolation(self):
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            self.assertRegex(path.read_text(encoding="utf-8"), r"(?m)^import tests\b", path.name)

    def test_programme_ai_uses_the_injected_registry(self):
        from radio import programme_ai
        from radio.programme_ai import Resolved, _station_label, search_scope
        reg = Registry({"providers": {"p": {"type": "spi", "hosts": ["epg.example.org"]}},
                        "stations": [{"key": "only_here", "names": ["Only Here"], "country": "ZZ", "provider": "p",
                                      "params": {"pi_url": "https://epg.example.org/{date}_PI.xml"}}]})
        res = Resolved(intent="search_programmes", fields={})
        with mock.patch.object(programme_ai, "load_registry", side_effect=AssertionError("global registry")):
            self.assertEqual(search_scope(res, favorites_keys=[], countries=["ZZ"], registry=reg), ["only_here"])
            index = types.SimpleNamespace(display={})
            self.assertEqual(_station_label("only_here", index, reg, country=True), "Only Here (ZZ)")


class StampTest(unittest.TestCase):
    """#6: the registry cache key changes on every save (inode), even with equal mtime and size."""

    def test_same_size_same_mtime_new_stamp(self):
        tmp = Path(tempfile.mkdtemp(prefix="erm-r2-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        state = guides.load_state(tmp)
        state["continents"]["europe"] = {"sha256": "a" * 64, "updated_at": 1, "enabled": True, "stations_updated_at": 0}
        guides.save_state(state, tmp)
        st1 = os.lstat(tmp / "state.json")
        one = guides.state_stamp(tmp)
        state["continents"]["europe"]["sha256"] = "b" * 64
        guides.save_state(state, tmp)
        os.utime(tmp / "state.json", ns=(st1.st_atime_ns, st1.st_mtime_ns))
        two = guides.state_stamp(tmp)
        self.assertEqual(os.lstat(tmp / "state.json").st_size, st1.st_size)
        self.assertNotEqual(one, two)


class OfflineUpdateTest(unittest.TestCase):
    """#7: Update all while offline stops after the index instead of walking every continent."""

    def test_no_station_requests_when_offline(self):
        from ui import app as app_mod
        fetched = []

        class Updater:
            def fetch_index(self, cancel=None):
                raise GuideError("offline", "network")

        rows = {}
        fake = types.SimpleNamespace(
            _guides_cancel_ev=None, _guide_row_state={}, _all_stations=[], guide_updater=Updater(),
            catalog_client=types.SimpleNamespace(fetch_continent=lambda cid, **kw: fetched.append(cid) or []),
            _guides_section=types.SimpleNamespace(set_busy=lambda *a: None),
            _guides_running=lambda: False,
            _set_guide_row=lambda cid, values: rows.setdefault(cid, []).append(values),
            _guides_finished=lambda text: None, _guide_error_line=lambda e: str(e))
        with mock.patch.object(app_mod, "run_in_background", lambda work, done: done(work(), None)), \
                mock.patch.object(app_mod.GLib, "idle_add", lambda fn, *a: fn(*a)):
            app_mod.EarthRadioApp._guides_update(fake, list(guides.CONTINENTS))
        self.assertEqual(fetched, [])
        self.assertEqual({cid: v[-1]["error"] for cid, v in rows.items()}, {c: "offline" for c in guides.CONTINENTS})


class StateValuesTest(unittest.TestCase):
    """#8: stored timestamps are ints in a sane range (no bool, no overflow in date formatting)."""

    def test_bad_timestamps_become_zero(self):
        tmp = Path(tempfile.mkdtemp(prefix="erm-r2-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        raw = {"format": 1, "index_version": 1, "continents": {
            "europe": {"sha256": "a" * 64, "updated_at": 10 ** 30, "stations_updated_at": True},
            "asia": {"sha256": "a" * 64, "updated_at": -5, "stations_updated_at": 1764633600}}}
        (tmp / "state.json").write_text(json.dumps(raw))
        state = guides.load_state(tmp)
        self.assertEqual((state["continents"]["europe"]["updated_at"],
                          state["continents"]["europe"]["stations_updated_at"]), (0, 0))
        self.assertEqual((state["continents"]["asia"]["updated_at"],
                          state["continents"]["asia"]["stations_updated_at"]), (0, 1764633600))


class SshKeygenPathTest(unittest.TestCase):
    """#9: ssh-keygen is looked up on a fixed PATH; the sign script ends its options with --."""

    def test_lookup_path_is_fixed(self):
        seen = {}

        def which(name, path=None):
            seen.update(name=name, path=path)
            return None

        with mock.patch.object(guides.shutil, "which", which), self.assertRaises(GuideError):
            guides.verify_signature(b"x", b"-----BEGIN SSH SIGNATURE-----\n")
        self.assertEqual(seen, {"name": "ssh-keygen", "path": "/usr/bin:/bin"})

    def test_sign_script_ends_options(self):
        text = (ROOT / "tools" / "guides" / "sign-guides.sh").read_text(encoding="utf-8")
        self.assertIn('-n radio-guides -- "$INDEX"', text)


class MainLastTest(unittest.TestCase):
    """#10: ``unittest.main()`` comes after every test class, so running a file directly runs them all."""

    def test_main_block_is_last(self):
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            text = path.read_text(encoding="utf-8")
            i = text.find('if __name__ == "__main__":')
            if i != -1:
                self.assertIsNone(re.search(r"(?m)^(class|def) ", text[i:]), path.name)


if __name__ == "__main__":
    unittest.main()
