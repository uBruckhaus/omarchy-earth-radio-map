"""Split the verified registry into signed-list files per continent (SPEC §10.1).

Usage: python3 -I mkguides.py REGISTRY.json OUT_DIR [--version N] [--date YYYY-MM-DD]

Writes OUT_DIR/<continent>.json for europe, north_america, south_america, asia, africa, oceania (same
format as programme_sources.json: version, generated, providers, stations, genre_map, plus "continent")
and OUT_DIR/index.json {"format": 1, "version": N, "generated", "continents": {id: {file, sha256,
stations, providers}}}. N defaults to the version of an existing OUT_DIR/index.json + 1 (else 1): the apps
refuse an index older than the one they installed. An old index.json.sig is removed; sign the new index
with sign-guides.sh. Each station goes to its "continent" field (fallback: the country table below);
a station with neither stays in the bundled registry only and is listed as a warning.

Data only: the apps validate every file as strictly as their bundled registry.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

CONTINENTS = ("europe", "north_america", "south_america", "asia", "africa", "oceania")
# ISO-3166-1 alpha-2 -> continent, identical to Earth Radio Map's radio/continents.py
_TABLE = {
    "europe": "AD AL AT AX BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SJ SK SM UA VA XK",
    "north_america": "AG AI AW BB BL BM BQ BS BZ CA CR CU CW DM DO GD GL GP GT HN HT JM KN KY LC MF MQ MS MX NI PA PM PR SV SX TC TT US VC VG VI",
    "south_america": "AR BO BR CL CO EC FK GF GY PE PY SR UY VE",
    "asia": "AE AF AM AZ BD BH BN BT CC CN CX GE HK ID IL IN IO IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM MN MO MV MY NP OM PH PK PS QA SA SG SY TH TJ TL TM TR TW UZ VN YE",
    "africa": "AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE KM LR LS LY MA MG ML MR MU MW MZ NA NE NG RE RW SC SD SH SL SN SO SS ST SZ TD TG TN TZ UG YT ZA ZM ZW",
    "oceania": "AS AU CK FJ FM GU KI MH MP NC NF NR NU NZ PF PG PN PW SB TK TO TV UM VU WF WS",
}
COUNTRY_TO_CONTINENT = {cc: cid for cid, codes in _TABLE.items() for cc in codes.split()}
MAX_FILE_BYTES = 1024 * 1024
MAX_STATIONS = 2000
MAX_PROVIDERS = 50


def station_continent(station: dict) -> str | None:
    """The station's "continent" field when it is one of CONTINENTS, else from its country."""
    cid = station.get("continent")
    if isinstance(cid, str) and cid in CONTINENTS:
        return cid
    return COUNTRY_TO_CONTINENT.get(str(station.get("country") or "").upper())


def encode(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def build(registry: dict, out: Path, version: int | None = None, date: str | None = None) -> dict:
    date = date or dt.date.today().isoformat()
    old = out / "index.json"
    if version is None:
        version = 1
        if old.is_file():
            try:
                version = int(json.loads(old.read_text(encoding="utf-8"))["version"]) + 1
            except (ValueError, KeyError, TypeError):
                raise SystemExit(f"{old}: unreadable, pass --version")
    providers = registry.get("providers") or {}
    genre_map = {k: v for k, v in (registry.get("genre_map") or {}).items() if not k.startswith("_")}
    per: dict[str, list] = {c: [] for c in CONTINENTS}
    for s in registry.get("stations") or []:
        cid = station_continent(s)
        if cid is None:
            print(f"warning: {s.get('key')}: no continent (field {s.get('continent')!r}, country "
                  f"{s.get('country')!r}), kept bundled only", file=sys.stderr)
            continue
        per[cid].append(s)
    out.mkdir(parents=True, exist_ok=True)
    index = {"format": 1, "version": version, "generated": date, "continents": {}}
    for cid in CONTINENTS:
        stations = per[cid]
        used = {p: providers[p] for p in sorted({s["provider"] for s in stations}) if p in providers}
        doc = {"version": registry.get("version", 1), "generated": date, "continent": cid,
               "providers": used, "stations": stations, "genre_map": genre_map}
        data = encode(doc)
        if len(data) > MAX_FILE_BYTES or len(stations) > MAX_STATIONS or len(used) > MAX_PROVIDERS:
            raise SystemExit(f"{cid}: over the limits (1 MiB, {MAX_STATIONS} stations, {MAX_PROVIDERS} providers)")
        (out / f"{cid}.json").write_bytes(data)
        index["continents"][cid] = {"file": f"{cid}.json", "sha256": hashlib.sha256(data).hexdigest(),
                                    "stations": len(stations), "providers": len(used)}
    data = encode(index)
    if len(data) > 64 * 1024:
        raise SystemExit("index.json over 64 KiB")
    (out / "index.json").write_bytes(data)
    sig = out / "index.json.sig"
    if sig.exists():
        sig.unlink()
    return index


def main(argv: list[str]) -> int:
    args = list(argv)
    version = date = None
    if "--version" in args:
        i = args.index("--version")
        version = int(args[i + 1])
        del args[i:i + 2]
    if "--date" in args:
        i = args.index("--date")
        date = args[i + 1]
        dt.date.fromisoformat(date)
        del args[i:i + 2]
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    registry = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    index = build(registry, Path(args[1]), version, date)
    for cid, e in index["continents"].items():
        print(f"{cid:14} {e['stations']:5} stations {e['providers']:3} providers  {e['sha256'][:16]}…")
    print(f"index version {index['version']} written; now sign it: sign-guides.sh {args[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
