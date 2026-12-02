"""Signed per-continent guide lists (SPEC §10): tools (mkguides.py, sign-guides.sh), signature check,
rollback, hash, validation, storage, effective registry, per-continent station refresh.

Uses a throwaway Ed25519 key made in a temp folder (never ~/.ssh) and a fake fetcher (no network)."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import guides, net  # noqa: E402
from radio.guides import GuideError, GuideUpdater  # noqa: E402
from radio.programme import REGISTRY_PATH, Registry, load_registry, public_host, safe_https_url  # noqa: E402
from radio.radio_browser import RadioBrowserClient, merge_continent  # noqa: E402
from radio.station import RadioStation  # noqa: E402

TOOLS = ROOT / "tools" / "guides"
SSH_KEYGEN = shutil.which("ssh-keygen")
BUNDLED = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def _load_mkguides():
    spec = importlib.util.spec_from_file_location("mkguides", TOOLS / "mkguides.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MKGUIDES = _load_mkguides()


class FakeServer:
    """raw.githubusercontent.com stand-in serving a folder; records the requests."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls: list[str] = []
        self.offline = False

    def __call__(self, url: str, *, max_bytes: int) -> bytes:
        self.calls.append(url)
        assert url.startswith(guides.BASE_URL)
        if self.offline:
            raise net.FetchError("network", "unreachable")
        path = self.folder / url[len(guides.BASE_URL):]
        if not path.is_file():
            raise net.FetchError("http_status", "HTTP 404", status=404)
        data = path.read_bytes()
        if len(data) > max_bytes:
            raise net.FetchError("too_large", "too large")
        return data


@unittest.skipIf(SSH_KEYGEN is None, "ssh-keygen not installed")
class GuideListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="erm-guides-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = self.tmp / "key" / "test-guides"
        self.key.parent.mkdir(mode=0o700)
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "guides@radio", "-f", str(self.key)],
                       check=True, stdin=subprocess.DEVNULL)
        pub = self.key.with_suffix(".pub").read_text().split()[:2]
        self.signers = f'guides@radio namespaces="radio-guides" {pub[0]} {pub[1]}'
        self.srv = self.tmp / "srv"
        self.state = self.tmp / "state"
        self.publish(BUNDLED, version=1)
        self.server = FakeServer(self.srv)
        self.updater = GuideUpdater(self.state, fetch=self.server, verify=self.verify)

    def verify(self, data: bytes, sig: bytes) -> None:
        guides.verify_signature(data, sig, allowed_signers=self.signers)

    def publish(self, registry: dict, *, version: int, key: Path | None = None) -> dict:
        with contextlib.redirect_stderr(io.StringIO()):            # "kept bundled only" warnings
            index = MKGUIDES.build(registry, self.srv, version, "2026-12-02")
        env = {**os.environ, "KEY": str(key or self.key)}
        subprocess.run(["sh", str(TOOLS / "sign-guides.sh"), str(self.srv)], check=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        return index

    def effective(self) -> Registry:
        return Registry(guides.effective_raw(BUNDLED, self.state))

    # --- tools

    def test_mkguides_splits_by_continent_and_counts_versions(self):
        index = json.loads((self.srv / "index.json").read_text())
        self.assertEqual((index["format"], index["version"]), (1, 1))
        self.assertEqual(list(index["continents"]), list(guides.CONTINENTS))
        eu = json.loads((self.srv / "europe.json").read_text())
        self.assertEqual((eu["continent"], len(eu["stations"])), ("europe", 151))
        self.assertEqual(index["continents"]["europe"]["sha256"],
                         hashlib.sha256((self.srv / "europe.json").read_bytes()).hexdigest())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(MKGUIDES.build(BUNDLED, self.srv)["version"], 2)     # next version by default
        self.assertFalse((self.srv / "index.json.sig").exists())             # stale signature removed

    def test_sign_script_needs_a_key(self):
        env = {**os.environ, "KEY": str(self.tmp / "missing")}
        proc = subprocess.run(["sh", str(TOOLS / "sign-guides.sh"), str(self.srv)], env=env,
                              capture_output=True, stdin=subprocess.DEVNULL)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"no signing key", proc.stderr)
        self.assertIn("${KEY:-$HOME/.ssh/radio-guides}", (TOOLS / "sign-guides.sh").read_text())

    def test_tools_match_the_shared_copies(self):
        shared = Path("/mnt/Data/Projects/radio-programme-shared/tools")
        if not shared.is_dir():
            self.skipTest("shared folder not here")
        for name in ("mkguides.py", "sign-guides.sh"):
            self.assertEqual((shared / name).read_bytes(), (TOOLS / name).read_bytes(), name)

    # --- check + update

    def test_check_then_update_and_switch_off(self):
        self.assertEqual(self.updater.status()["europe"]["update_available"], None)   # not checked yet
        index = self.updater.fetch_index()
        self.assertEqual(index.version, 1)
        self.assertTrue(self.updater.status()["europe"]["update_available"])
        self.assertEqual(self.server.calls, [guides.BASE_URL + "index.json", guides.BASE_URL + "index.json.sig"])
        res = self.updater.update("europe", index=index)
        self.assertTrue(res.changed)
        self.assertEqual(res.stations, 151)
        self.assertFalse(self.updater.status()["europe"]["update_available"])
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o700)
        for name in ("europe.json", "state.json"):
            self.assertEqual(stat.S_IMODE(os.stat(self.state / name).st_mode), 0o600)
        self.assertEqual(len(self.effective().stations), 205)
        again = self.updater.update("europe")                                   # same list: nothing loaded
        self.assertFalse(again.changed)
        self.assertNotIn(guides.BASE_URL + "europe.json", self.server.calls[-2:])
        self.updater.set_enabled("europe", False)
        rest = self.effective().stations                                        # no guides for Europe
        self.assertEqual((len(rest), {s.continent for s in rest} & {"europe"}), (205 - 151, set()))
        self.updater.set_enabled("europe", True)
        self.assertEqual(len(self.effective().stations), 205)

    def test_a_newer_list_replaces_the_bundled_continent(self):
        newer = json.loads(json.dumps(BUNDLED))
        newer["stations"] = [s for s in newer["stations"] if s["key"] != "dlf"]
        self.publish(newer, version=2)
        self.updater.update("europe")
        keys = {s.key for s in self.effective().stations}
        self.assertNotIn("dlf", keys)
        self.assertIn("wdr_5", keys)
        self.assertEqual(guides.load_state(self.state)["index_version"], 2)

    def test_rollback_is_refused(self):
        self.publish(BUNDLED, version=3)
        self.updater.update("europe")
        self.publish(BUNDLED, version=2)
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "rollback")

    def test_bad_or_foreign_signature(self):
        raw = (self.srv / "index.json").read_bytes()
        (self.srv / "index.json").write_bytes(raw.replace(b'"version": 1', b'"version": 9'))
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "signature")
        other = self.tmp / "key" / "other"
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True,
                       stdin=subprocess.DEVNULL)
        self.publish(BUNDLED, version=1, key=other)
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "signature")
        (self.srv / "index.json.sig").write_text("not a signature")
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "signature")
        self.assertFalse((self.state / "europe.json").exists())

    def test_hash_mismatch_keeps_the_installed_list(self):
        self.updater.update("europe")
        before = (self.state / "europe.json").read_bytes()
        newer = json.loads(json.dumps(BUNDLED))
        newer["stations"] = newer["stations"][:5]
        self.publish(newer, version=2)
        (self.srv / "europe.json").write_bytes((self.srv / "europe.json").read_bytes() + b" ")
        with self.assertRaises(GuideError) as ctx:
            self.updater.update("europe")
        self.assertEqual(ctx.exception.code, "hash")
        self.assertEqual((self.state / "europe.json").read_bytes(), before)
        self.assertEqual(len(self.effective().stations), 205)

    def test_tampered_installed_file_is_ignored(self):
        self.updater.update("europe")
        path = self.state / "europe.json"
        os.chmod(path, 0o600)
        path.write_bytes(path.read_bytes().replace(b"Deutschlandfunk", b"Evilfunk"))
        self.assertIn("dlf", {s.key for s in self.effective().stations})        # bundled entry used
        self.assertNotIn("Evilfunk", json.dumps([s.names for s in self.effective().stations]))

    def test_network_errors(self):
        self.server.offline = True
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "offline")
        self.server.offline = False
        (self.srv / "index.json").unlink()
        with self.assertRaises(GuideError) as ctx:
            self.updater.fetch_index()
        self.assertEqual(ctx.exception.code, "http")
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(GuideError) as ctx:
            self.updater.update("europe", cancel=cancel)
        self.assertEqual(ctx.exception.code, "cancelled")

    def test_effective_registry_is_what_the_app_loads(self):
        cfg = self.tmp / "cfg"
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg)}):
            folder = guides.guides_dir(create=True)
            updater = GuideUpdater(folder, fetch=self.server, verify=self.verify)
            self.assertIsNotNone(load_registry().by_key("dlf"))
            updater.set_enabled("europe", False)
            self.assertIsNone(load_registry().by_key("dlf"))
            updater.set_enabled("europe", True)
            self.assertIsNotNone(load_registry().by_key("dlf"))


class ValidationTest(unittest.TestCase):
    def doc(self, **kw):
        doc = {"continent": "europe", "providers": {"p1": {"type": "spi", "hosts": ["epg.example.org"]}},
               "stations": [{"key": "s1", "names": ["One"], "country": "DE", "provider": "p1",
                             "params": {"pi_url": "https://epg.example.org/{date}_PI.xml"}}]}
        doc.update(kw)
        return doc

    def test_unknown_things_are_dropped_not_fatal(self):
        doc = self.doc()
        doc["providers"]["evil"] = {"type": "exec", "hosts": ["epg.example.org"]}
        doc["providers"]["extra"] = {"type": "spi", "hosts": ["epg.example.org"], "command": "rm"}
        doc["stations"] += [
            {"key": "us", "names": ["US"], "country": "US", "provider": "p1",
             "params": {"pi_url": "https://epg.example.org/x"}},                       # other continent
            {"key": "odd", "names": ["Odd"], "country": "DE", "provider": "p1", "script": "x",
             "params": {"pi_url": "https://epg.example.org/x"}},                        # unknown field
            {"key": "s1", "names": ["Dup"], "country": "DE", "provider": "p1",
             "params": {"pi_url": "https://epg.example.org/x"}},                        # duplicate key
        ]
        clean, problems = guides.validate_continent(doc, "europe")
        self.assertEqual(list(clean["providers"]), ["p1"])
        self.assertEqual([s["key"] for s in clean["stations"]], ["s1"])
        self.assertEqual(len(problems), 5)

    def test_wrong_shape_is_refused(self):
        for bad in ([], self.doc(continent="asia"), self.doc(stations={}),
                    self.doc(stations=[{}] * (guides.MAX_STATIONS_PER_FILE + 1))):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(GuideError):
                guides.validate_continent(bad, "europe")

    def test_hosts_must_be_public_dns_names(self):
        for host in ("127.0.0.1", "10.0.0.1", "localhost", "[::1]", "a", "epg.example.123", "-x.example.org"):
            self.assertFalse(public_host(host), host)
        for host in ("epg.musicradio.com", "xn--bcher-kva.example", "a.b.de"):
            self.assertTrue(public_host(host), host)
        hosts = ["epg.example.org"]
        self.assertTrue(safe_https_url("https://epg.example.org/x_PI.xml", hosts))
        self.assertTrue(safe_https_url("https://epg.example.org:443/x", hosts))
        for url in ("http://epg.example.org/x", "https://epg.example.org:8443/x", "https://u:p@epg.example.org/x",
                    "https://other.example.org/x", "https://epg.example.org/a b", "https://127.0.0.1/x"):
            self.assertFalse(safe_https_url(url, hosts + ["127.0.0.1"]), url)
        reg = Registry({"providers": {"p": {"type": "spi", "hosts": ["epg.example.org", "192.168.1.2"]}},
                        "stations": [{"key": "a", "names": ["A"], "country": "DE", "provider": "p",
                                      "params": {"pi_url": "https://192.168.1.2/x"}},
                                     {"key": "b", "names": ["B"], "country": "DE", "provider": "p",
                                      "params": {"pi_url": "https://epg.example.org:8443/x"}},
                                     {"key": "c", "names": ["C"], "country": "DE", "provider": "p",
                                      "params": {"pi_url": "https://epg.example.org/{date}_PI.xml"}}]})
        self.assertEqual(reg.providers["p"].hosts, ("epg.example.org",))
        self.assertEqual([s.key for s in reg.stations], ["c"])

    def test_index_parsing(self):
        good = {"format": 1, "version": 4, "generated": "2026-12-02", "continents": {
            "europe": {"file": "europe.json", "sha256": "a" * 64, "stations": 3, "providers": 1},
            "atlantis": {"file": "x.json", "sha256": "b" * 64}}}
        idx = guides.parse_index(json.dumps(good).encode())
        self.assertEqual((idx.version, list(idx.continents)), (4, ["europe"]))
        for bad in ({**good, "format": 2}, {**good, "version": 0}, {**good, "version": True},
                    {**good, "continents": {"europe": {"file": "../x.json", "sha256": "a" * 64}}},
                    {**good, "continents": {"europe": {"file": "europe.json", "sha256": "z"}}}):
            with self.subTest(bad=bad), self.assertRaises(GuideError):
                guides.parse_index(json.dumps(bad).encode())
        with self.assertRaises(GuideError):
            guides.parse_index(b"\xff")

    def test_default_fetch_policy_and_missing_ssh_keygen(self):
        seen = {}

        def fake_fetch(url, **kw):
            seen.update(kw, url=url)
            return b"{}"

        with mock.patch.object(net, "fetch", fake_fetch):
            guides._fetch_default(guides.BASE_URL + "index.json", max_bytes=guides.MAX_INDEX_BYTES)
        self.assertEqual(seen["max_redirects"], 0)
        self.assertEqual(seen["max_bytes"], 64 * 1024)
        self.assertTrue(seen["allow_host"]("raw.githubusercontent.com"))
        self.assertFalse(seen["allow_host"]("github.com"))
        self.assertEqual(seen["headers"]["User-Agent"], guides.USER_AGENT)
        self.assertTrue(guides.BASE_URL.startswith("https://raw.githubusercontent.com/uBruckhaus/omarchy-earth-radio-map/main/guides/"))
        with mock.patch.object(guides.shutil, "which", lambda _n, path=None: None):
            with self.assertRaises(GuideError) as ctx:
                guides.verify_signature(b"x", b"-----BEGIN SSH SIGNATURE-----\n")
        self.assertEqual(ctx.exception.code, "no_ssh_keygen")
        self.assertIn('guides@radio namespaces="radio-guides" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILvN6j4u9Zt6'
                      'KjftE5AdoX3KkEvfiaBFfXkkXiWD3Vb3', guides.ALLOWED_SIGNERS)

    def test_verify_runs_ssh_keygen_with_a_fixed_argv(self):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        guides.verify_signature(b"data", b"-----BEGIN SSH SIGNATURE-----\nx", ssh_keygen="/usr/bin/ssh-keygen", run=run)
        argv, kw = calls[0]
        self.assertEqual(argv[:3], ["/usr/bin/ssh-keygen", "-Y", "verify"])
        self.assertEqual(argv[5:9], ["-I", "guides@radio", "-n", "radio-guides"])
        self.assertEqual((kw["input"], kw["timeout"]), (b"data", 10.0))
        self.assertNotIn("shell", kw)
        self.assertEqual((kw["stdout"], kw["stderr"]), (subprocess.DEVNULL, subprocess.DEVNULL))   # nothing read


def st(uuid: str, cc: str, votes: int = 0) -> RadioStation:
    s = RadioStation.from_api_dict({"stationuuid": uuid, "name": uuid, "url": f"https://s.example.org/{uuid}",
                                    "countrycode": cc, "votes": votes})
    assert s is not None
    return s


class StationRefreshTest(unittest.TestCase):
    def test_fetch_continent_country_by_country(self):
        client = RadioBrowserClient(cache_path=Path(tempfile.gettempdir()) / "never-written.json")
        asked = []

        def get_json(path, timeout=0):
            asked.append(path)
            cc = path.split("/bycountrycodeexact/")[1][:2]
            if cc == "DE":
                return [{"stationuuid": f"de{i}", "name": f"de{i}", "url": f"https://s.example.org/de{i}",
                         "countrycode": "DE"} for i in range(3)]
            return []

        progress = []
        with mock.patch.object(client, "_get_json", get_json):
            got = client.fetch_continent("europe", per_country=5, progress=lambda d, t: progress.append((d, t)))
        self.assertEqual([s.uuid for s in got], ["de0", "de1", "de2"])
        self.assertTrue(all(p.startswith("/json/stations/bycountrycodeexact/") and "limit=5" in p for p in asked))
        self.assertLessEqual(len(asked), 60)
        self.assertEqual(progress[-1][0], progress[-1][1])
        with mock.patch.object(client, "_get_json", lambda p, timeout=0: None):
            self.assertEqual(client.fetch_continent("europe"), [])                  # offline: nothing replaced
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(client, "_get_json", get_json):
            self.assertEqual(client.fetch_continent("europe", cancel=cancel), [])

    def test_merge_replaces_only_that_continent(self):
        base = [st("old-de", "DE", 5), st("us", "US", 9), st("jp", "JP", 1)]
        fresh = [st("new-de", "DE", 7), st("fr", "FR", 3), st("stray-us", "US", 50)]
        merged = merge_continent(base, fresh, "europe")
        self.assertEqual([s.uuid for s in merged], ["us", "new-de", "fr", "jp"])
        capped = merge_continent(base, fresh, "europe", cap=3)
        self.assertEqual([s.uuid for s in capped], ["us", "new-de", "jp"])



class SectionTextTest(unittest.TestCase):
    def setUp(self):
        try:
            from ui import guides_section
        except (ImportError, ValueError):  # pragma: no cover - GTK 4 missing
            self.skipTest("GTK 4 not available")
        self.gs = guides_section
        from radio.i18n import set_language
        set_language("en")
        self.addCleanup(set_language, "en")

    def test_row_texts(self):
        Row = self.gs.ContinentRow
        self.assertEqual(self.gs.counts_text(Row("europe", 1200, 139)), "1200 stations in your list · programme guides for 139 stations")
        self.assertEqual(self.gs.counts_text(Row("europe", 1200, 139, enabled=False)), "1200 stations in your list · programme guides off")
        self.assertEqual(self.gs.status_text(Row("asia")), "Never updated")
        self.assertEqual(self.gs.status_text(Row("asia", available=True)), "Update available")
        self.assertEqual(self.gs.status_text(Row("asia", busy=True, progress="Asia: stations 3/53…")),
                         "Asia: stations 3/53…")
        self.assertTrue(self.gs.status_text(Row("asia", updated_at=1796248800)).startswith("Updated "))
        self.assertEqual(self.gs.continent_name("north_america"), "North America")

    def test_every_error_code_has_a_translated_text(self):
        from radio.i18n import set_language
        codes = {"offline", "http", "signature", "no_ssh_keygen", "format", "rollback", "hash", "invalid", "missing",
                 "storage", "stations"}
        self.assertEqual(codes, set(self.gs.ERROR_TEXTS))
        set_language("de")
        self.assertEqual(self.gs.error_text("signature"), "Die Signatur der Liste ist ungültig: nichts wurde geändert.")
        self.assertEqual(self.gs.error_text(""), "")


class RegistryGrowthTest(unittest.TestCase):
    """2026-12-02: abc_au / npr_composer accepted, stations go by their "continent" field."""

    def test_new_types_and_the_continent_field(self):
        abc = BUNDLED["providers"]["abc_au"]
        doc = {"continent": "oceania", "providers": {"abc_au": abc},
               "stations": [{"key": "a", "names": ["A"], "country": "AU", "continent": "oceania", "provider": "abc_au",
                             "params": {"network": "rn", "service_id": "RN", "timezone": "Australia/Sydney"}},
                            {"key": "b", "names": ["B"], "country": "ZZ", "continent": "oceania", "provider": "abc_au",
                             "params": {"network": "rn", "service_id": "RN", "timezone": "Australia/Sydney"}},
                            {"key": "c", "names": ["C"], "country": "AU", "continent": "asia", "provider": "abc_au",
                             "params": {"network": "rn", "service_id": "RN", "timezone": "Australia/Sydney"}}]}
        clean, problems = guides.validate_continent(doc, "oceania")
        self.assertEqual([s["key"] for s in clean["stations"]], ["a", "b"])
        self.assertEqual(problems, ["station c dropped"])
        npr = {"continent": "north_america", "providers": {"npr_composer": BUNDLED["providers"]["npr_composer"]},
               "stations": [s for s in BUNDLED["stations"] if s["provider"] == "npr_composer"]}
        self.assertEqual(len(guides.validate_continent(npr, "north_america")[0]["stations"]), 4)

    def test_mkguides_uses_the_continent_field(self):
        plain = {k: v for k, v in BUNDLED["stations"][0].items() if k != "continent"}
        reg = {"providers": BUNDLED["providers"], "genre_map": {}, "stations": [
            {**plain, "key": "x1", "country": "ZZ", "continent": "asia"},
            {**plain, "key": "x2", "country": "DE"},
            {**plain, "key": "x3", "country": "ZZ"}]}
        tmp = Path(tempfile.mkdtemp(prefix="erm-mkg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            index = MKGUIDES.build(reg, tmp, 1, "2026-12-02")
        self.assertEqual((index["continents"]["asia"]["stations"], index["continents"]["europe"]["stations"]), (1, 1))
        self.assertIn("x3", err.getvalue())
        per = {cid: e["stations"] for cid, e in MKGUIDES.build(BUNDLED, tmp, 2, "2026-12-02")["continents"].items()}
        self.assertEqual(per, {"europe": 151, "north_america": 14, "south_america": 3, "asia": 6, "africa": 3,
                               "oceania": 28})


if __name__ == "__main__":
    unittest.main()
