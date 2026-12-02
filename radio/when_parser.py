"""Deterministic DE + EN rule parser and resolver for "Programme & schedule" requests (SPEC §7).

Shared rules: ``radio-programme-shared/corpus/date_rules.md``; test corpus ``intent_corpus.json``.

- :class:`StationIndex` finds station names in free text (favorites + registry aliases): longest
  whole-word span, exact aliases first, then fuzzy forms (spaces dropped: "WDR5"; a broadcaster
  prefix dropped: "Radio 3" -> BBC Radio 3 / rbb radio3 = ambiguous, "5 Live").
- :func:`parse_request` turns a request into the same flat object the AI returns (``intent_schema.json``)
  plus parser facts (an exact instant for "in 20 minutes", whether an hour was said bare).
- :func:`resolve` turns that object (from the AI or from the rules) into absolute local dates and
  times: "at 7" -> the next future 07:00, today's passed bare hour -> +12 h ("assumed"), repeats ->
  their first occurrence, DST gap/fold per SPEC §2, stop times -> durations, stations -> keys.
- :func:`calendar_table` is the 14-day calendar the AI prompt carries ("copy dates, never compute").

Pure standard library; no network, no GTK.
"""

from __future__ import annotations

import datetime as _dt
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from .schedules import local_zone_name, resolve_local

INTENTS = ("search_programmes", "schedule_start", "list_schedules", "delete_schedule", "modify_schedule", "unclear")
REPEATS = ("once", "daily", "weekdays", "weekends", "weekly")
DAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
FIELDS = ("intent", "stations", "day_from", "day_to", "time_from", "time_to", "duration_min", "repeat",
          "weekdays", "keywords", "genres", "schedule_ref", "when_text")
MAX_RANGE_DAYS = 14
MAX_DURATION = 720

_UTC = _dt.timezone.utc

# --------------------------------------------------------------------------- text helpers


def _ascii_fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def fold_de(text: str) -> str:
    """Lower-case; German umlauts spelled out (ä->ae, ö->oe, ü->ue, ß->ss); other accents dropped."""
    text = unicodedata.normalize("NFC", text).lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(a, b)
    return _ascii_fold(text)


def _token_norm(token: str) -> list[str]:
    t = _ascii_fold(token.lower())
    return re.sub(r"[^a-z0-9]+", " ", t).split()


def _tokens(text: str) -> list[tuple[str, int, int]]:
    out = []
    for m in re.finditer(r"[^\W_]+", text):
        for norm in _token_norm(m.group(0)):
            out.append((norm, m.start(), m.end()))
    return out


# --------------------------------------------------------------------------- stations

BROADCASTER_PREFIXES = frozenset("bbc orf npo wdr swr br mdr rbb hr sr ard dlf".split())


@dataclass
class StationHit:
    said: str
    keys: tuple[str, ...]          # () = not a known station
    start: int = -1
    end: int = -1

    @property
    def ambiguous(self) -> bool:
        return len(self.keys) > 1


class StationIndex:
    """Known stations: (name, key) pairs; one key may have many names."""

    def __init__(self, entries: Iterable[tuple[str, str]] = ()) -> None:
        self.display: dict[str, str] = {}
        self._exact: dict[tuple[str, ...], set[str]] = {}
        self._fuzzy: dict[str, set[str]] = {}
        for name, key in entries:
            self.add(name, key)

    def add(self, name: str, key: str) -> None:
        toks = tuple(_token_norm(name or ""))
        if not toks or not key:
            return
        self.display.setdefault(key, name)
        self._exact.setdefault(toks, set()).add(key)
        variants = [toks]
        if toks[0] in BROADCASTER_PREFIXES and len(toks) >= 3:
            variants.append(toks[1:])
        if toks[:2] == ("bbc", "radio") and len(toks) >= 4:
            variants.append(toks[2:])
        for v in variants:
            self._fuzzy.setdefault("".join(v), set()).add(key)

    def __len__(self) -> int:
        return len(self.display)

    def _span_keys(self, norms: tuple[str, ...]) -> tuple[int, set[str]]:
        exact = self._exact.get(norms)
        if exact:
            return 0, exact
        fuzzy = self._fuzzy.get("".join(norms))
        if fuzzy and len("".join(norms)) >= 2:
            return 1, fuzzy
        return 9, set()

    def find(self, text: str, limit: int = 5) -> list[StationHit]:
        """Non-overlapping station spans in ``text``: longest first, exact before fuzzy."""
        toks = _tokens(text)
        cands = []
        for i in range(len(toks)):
            for n in range(min(6, len(toks) - i), 0, -1):
                norms = tuple(t[0] for t in toks[i:i + n])
                level, keys = self._span_keys(norms)
                if keys:
                    cands.append((-n, level, i, n, tuple(sorted(keys))))
        cands.sort()
        used: set[int] = set()
        hits: list[StationHit] = []
        for _neg, _level, i, n, keys in cands:
            idx = set(range(i, i + n))
            if idx & used:
                continue
            used |= idx
            start, end = toks[i][1], toks[i + n - 1][2]
            hits.append(StationHit(text[start:end], keys, start, end))
        hits.sort(key=lambda h: h.start)
        return hits[:limit]

    def resolve_name(self, name: str) -> tuple[str, ...]:
        """Keys for one station name as the AI or the user wrote it (whole name first, then a span)."""
        toks = tuple(_token_norm(name or ""))
        if not toks:
            return ()
        level, keys = self._span_keys(toks)
        if keys:
            return tuple(sorted(keys))
        hits = self.find(name, limit=1)
        return hits[0].keys if hits else ()


# --------------------------------------------------------------------------- calendar


def _date(text: Any) -> _dt.date | None:
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return _dt.date.fromisoformat(text)
    except ValueError:
        return None


def _hm(text: Any) -> tuple[int, int] | None:
    if not isinstance(text, str):
        return None
    m = re.fullmatch(r"(\d{2}):(\d{2})", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)), int(m.group(2))


def _fmt_hm(h: int, m: int) -> str:
    return f"{h % 24:02d}:{m:02d}"


_WD_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_WD_DE = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")


def week_ranges(today: _dt.date) -> dict[str, tuple[_dt.date, _dt.date]]:
    sunday = today + _dt.timedelta(days=6 - today.weekday())
    sat = sunday - _dt.timedelta(days=1)
    this_weekend = (today if today.weekday() >= 5 else sat, sunday)
    next_mon = today + _dt.timedelta(days=7 - today.weekday())
    return {
        "this_week": (today, sunday),
        "this_weekend": this_weekend,
        "next_week": (next_mon, next_mon + _dt.timedelta(days=6)),
        "next_weekend": (this_weekend[1] + _dt.timedelta(days=6), this_weekend[1] + _dt.timedelta(days=7)),
    }


def calendar_table(now: _dt.datetime) -> str:
    """The prompt's calendar (format of corpus/calendar_table_example.txt)."""
    today = now.date()
    off = now.utcoffset() or _dt.timedelta(0)
    sign = "+" if off >= _dt.timedelta(0) else "-"
    mins = abs(int(off.total_seconds())) // 60
    zone = local_zone_name(now.tzinfo) if now.tzinfo is not None else "UTC"
    wd = today.weekday()
    lines = [
        f"NOW: {_WD_EN[wd]} ({_WD_DE[wd]}) {today.isoformat()} {now:%H:%M}, time zone {zone} "
        f"(UTC{sign}{mins // 60:02d}:{mins % 60:02d})",
        "CALENDAR (copy dates from this table, never compute them):",
    ]
    tags = {0: "today / heute", 1: "tomorrow / morgen", 2: "day after tomorrow / übermorgen"}
    for i in range(14):
        d = today + _dt.timedelta(days=i)
        tag = f"  = {tags[i]}" if i in tags else ""
        lines.append(f"  {_WD_EN[d.weekday()][:3]} {d.isoformat()}  {_WD_EN[d.weekday()]} / {_WD_DE[d.weekday()]}{tag}")
    r = week_ranges(today)

    def rng(k: str) -> str:
        a, b = r[k]
        return f"{_WD_EN[a.weekday()][:3]} {a.isoformat()} .. {_WD_EN[b.weekday()][:3]} {b.isoformat()}"

    lines += [
        "RANGES:",
        f"  this week / diese Woche = {rng('this_week')}",
        f"  this weekend / am Wochenende / dieses Wochenende = {rng('this_weekend')}",
        f"  next week / nächste Woche = {rng('next_week')}",
        f"  next weekend / nächstes Wochenende = {rng('next_weekend')}",
        "WEEKDAY NAMES (next occurrence; today's weekday means today only while the asked time is still ahead):",
    ]
    for i in range(7):
        d = today + _dt.timedelta(days=(i - wd) % 7)
        extra = f" (or {(d + _dt.timedelta(days=7)).isoformat()} if the time has passed)" if d == today else ""
        lines.append(f"  {_WD_EN[i]} / {_WD_DE[i]} = {_WD_EN[i][:3]} {d.isoformat()}{extra}")
    lines += [
        "DAY PARTS: morning/morgens/früh 05:00-12:00, afternoon/nachmittags 12:00-18:00, evening/abends/tonight/"
        "heute Abend 18:00-23:00, night/nachts/heute Nacht 22:00-05:00 (ends on the next day).",
        "RULES: dates only from this table; times as HH:MM 24 h ('8 pm' / '8 Uhr abends' / 'heute Abend um 8' = "
        "20:00, a bare 'at 7' / 'um 7' = 07:00; the app moves past times); null for everything the user did not say.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- rule parser vocabulary

_NUM_DE = {
    "eins": 1, "zwei": 2, "drei": 3, "vier": 4, "fuenf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9,
    "zehn": 10, "elf": 11, "zwoelf": 12, "dreizehn": 13, "vierzehn": 14, "fuenfzehn": 15, "sechzehn": 16,
    "siebzehn": 17, "achtzehn": 18, "neunzehn": 19, "zwanzig": 20, "einundzwanzig": 21, "zweiundzwanzig": 22,
    "dreiundzwanzig": 23, "vierundzwanzig": 24, "dreissig": 30, "vierzig": 40, "fuenfundvierzig": 45,
    "fuenfzig": 50, "sechzig": 60, "neunzig": 90,
}
_NUM_EN = {
    "zero": 0, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "twenty-one": 21, "twenty-two": 22,
    "twenty-three": 23, "twenty-four": 24, "thirty": 30, "forty": 40, "forty-five": 45, "fifty": 50,
    "sixty": 60, "ninety": 90,
}
_UNIT = r"(?:minuten|minute|min|minutes|mins|stunden|stunde|std|hours|hour|hrs|h)"
_WEEKDAYS = {
    "montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3, "freitag": 4, "samstag": 5, "sonnabend": 5,
    "sonntag": 6, "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5,
    "sunday": 6, "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
_WD_RE = "|".join(sorted((k for k in _WEEKDAYS if len(k) > 3), key=len, reverse=True))
_PARTS = {  # day part -> (window from, window to, pm qualifier)
    "morning": ("05:00", "12:00", False), "evening": ("18:00", "23:00", True),
    "afternoon": ("12:00", "18:00", True), "night": ("22:00", "05:00", True), "noon": ("12:00", "14:00", False),
}
_PART_WORDS = [
    (r"\b(?:heute abend|tonight|this evening|in the evening|abends|abend|evening)\b", "evening"),
    (r"\b(?:heute nacht|in der nacht|nachts|nacht|overnight|at night|night)\b", "night"),
    (r"\b(?:heute nachmittag|nachmittags|nachmittag|this afternoon|in the afternoon|afternoon)\b", "afternoon"),
    (r"\b(?:morgens|frueh|vormittags|vormittag|this morning|in the morning|morning)\b", "morning"),
    (r"\b(?:mittags|noon|midday)\b", "noon"),
]
_SEARCH_TRIGGERS = re.compile(
    r"\b(?:was laeuft|was lauft|was kommt|was gibt es|gibt es|wann kommt|wann laeuft|sendet|what'?s on|what is on|"
    r"what'?s playing|when is|shows? about|any|show me the program\w*)\b|programm|program|sendung")
_SCHEDULE_VERBS = re.compile(
    r"\b(?:starte|starten|start|spiel|spiele|spielen|play|einschalten|anschalten|schalte|schalt|weck mich|"
    r"wecke mich|wake me|wake me up|plane|planen|nimm|turn on|switch on|schedule|put on)\b")
_LIST_RE = re.compile(
    r"\b(?:(?:zeig|zeige|liste|list|show)\b.*\b(?:starts?|termine?|zeitplaene?|zeitplan|schedules?|geplant\w*)|"
    r"welche starts|was ist geplant|habe ich geplant|hab ich geplant|what'?s scheduled|what is scheduled|"
    r"my scheduled|meine geplanten)\b")
_DELETE_RE = re.compile(r"\b(?:loesch\w*|losch\w*|entfern\w*|streich\w*|delete|remove|cancel)\b.*"
                        r"\b(?:starts?|termine?|schedules?|weckers?|wecker)\b|"
                        r"\b(?:starts?|termine?|schedules?)\b.*\b(?:loeschen|entfernen|delete|remove|cancel)\b")
_MODIFY_RE = re.compile(r"\b(?:aender\w*|ander\w*|verschieb\w*|verleg\w*|mach\w*|change|move|reschedule|make|"
                        r"let|set)\b.*\bstarts?\b|\bstarts?\b.*\b(?:stop|stoppen|aendern|verschieben)\b")

_STOP = frozenset("""
was laeuft lauft kommt kommen gibt es gibts im in auf am an um zum zur der die das den dem des ein eine einen
einer einem eines mit ueber uber von vom und oder sendung sendungen programm programme programmen heute morgen
frueh fruh abend abends nacht nachts nachmittag nachmittags vormittag vormittags mittag mittags woche wochenende
naechste naechsten naechstes naechster diese dieses diesen dieser kommende kommenden wann welche welcher welches
zeig zeige mir mal bitte hoeren horen uhr zwischen bis ab fuer fur lang ich du man noch auch etwas irgendwas alle
sendet tagen tage tag jetzt gerade sender radio gibt's laeufts
what whats s is are any the a an about show shows me of on in at for to from between and or this next tonight
today tomorrow morning evening afternoon night overnight weekend weekends week days day there some find list when
which programme programmes program programs playing play start give tell please there's my i can you get
""".split())
_STOP_WEEKDAYS = frozenset(set(_WEEKDAYS) | {w + "s" for w in _WEEKDAYS})
_REF_GENERIC = frozenset({"start", "starts", "starte", "starten", "startet", "geplant", "geplanten", "geplante",
                          "scheduled", "schedule", "loesche", "losche", "delete", "remove", "entferne", "move",
                          "verschiebe", "change", "aendere", "andere", "mach", "make", "let", "stop", "stopp"})


def ref_words(text: str) -> list[str]:
    """The words of a station or schedule reference that can name an entry (no days, times, filler)."""
    out = []
    for raw in re.split(r"[^\w]+", text or ""):
        w = _kfold(raw)
        if len(w) < 3 or w.isdigit() or fold_de(raw) in _STOP or w in _STOP or w in _STOP_WEEKDAYS:
            continue
        if w in _REF_GENERIC or fold_de(raw) in _REF_GENERIC:
            continue
        out.append(w)
    return out


# keyword equivalents DE <-> EN (SPEC: add the other language's word when known)
_EQUIV = {
    "wissenschaft": "science", "science": "wissenschaft", "nachrichten": "news", "news": "nachrichten",
    "klassik": "classical", "classical": "klassik", "geschichte": "history", "history": "geschichte",
    "wirtschaft": "economy", "economy": "wirtschaft", "politik": "politics", "politics": "politik",
    "kinder": "children", "children": "kinder", "horspiel": "radio drama", "krimi": "crime",
    "konzert": "concert", "concert": "konzert", "musik": "music", "music": "musik", "kultur": "culture",
    "culture": "kultur", "fussball": "football", "football": "fussball", "literatur": "literature",
    "literature": "literatur", "religion": "religion", "kabarett": "comedy", "comedy": "kabarett",
}


@dataclass
class ParseFacts:
    """What the rules found beyond the schema object."""
    exact_start: int | None = None          # epoch for "in 20 minutes"
    bare_hour: bool = False                 # "um 7" / "at 7" without am/pm/qualifier
    station_hits: list[StationHit] = field(default_factory=list)
    midnight: bool = False
    from_rules: bool = False                # False: the values came from the AI


def _empty(intent: str = "unclear") -> dict[str, Any]:
    obj = {k: None for k in FIELDS}
    obj["intent"] = intent
    return obj


class _Text:
    """Folded text that matches are consumed from (so a number is never read twice)."""

    def __init__(self, text: str) -> None:
        self.s = " " + text + " "
        self.when: list[tuple[int, str]] = []

    def take(self, pattern: str, *, when: bool = True) -> re.Match | None:
        m = re.search(pattern, self.s)
        if m:
            if when:
                self.when.append((m.start(), m.group(0).strip()))
            self.s = self.s[: m.start()] + " " * (m.end() - m.start()) + self.s[m.end():]
        return m

    def has(self, pattern: str) -> bool:
        return re.search(pattern, self.s) is not None


def _prepare(text: str) -> str:
    s = fold_de(text)
    s = re.sub(r"[‐-―]", "-", s)
    s = re.sub(r"[?!,;]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    phrases = [
        (r"\b(?:in )?(?:einer |eine )?dreiviertel ?stunde\b", "45 minuten"),
        (r"\b(?:einer |eine |einen )?halben? stunde\b", "30 minuten"),
        (r"\bhalf an hour\b|\bhalf hour\b|\ba half hour\b", "30 minutes"),
        (r"\b(?:anderthalb|eineinhalb) stunden\b|\b(?:one and a half|1\.5) hours\b|\ban hour and a half\b",
         "90 minuten"),
        (r"\b(?:einer |eine )?viertel ?stunde\b|\ba quarter of an hour\b|\bquarter of an hour\b", "15 minuten"),
    ]
    for pat, rep in phrases:
        s = re.sub(pat, rep, s)
    s = re.sub(r"\b(?:ein|eine|einer|einem|einen)\s+(?=" + _UNIT + r"\b)", "1 ", s)
    s = re.sub(r"\b(?:a|an|one)\s+(?=" + _UNIT + r"\b)", "1 ", s)
    for word, num in sorted(_NUM_EN.items(), key=lambda kv: -len(kv[0])):
        s = re.sub(r"\b" + re.escape(word) + r"\b", str(num), s)
    for word, num in sorted(_NUM_DE.items(), key=lambda kv: -len(kv[0])):
        s = re.sub(r"\b" + word + r"\b", str(num), s)
    return s


def _unit_minutes(num: int, unit: str) -> int:
    return num * 60 if unit.startswith(("stund", "std", "hour", "hr")) or unit == "h" else num


def _next_weekday(today: _dt.date, wd: int) -> _dt.date:
    return today + _dt.timedelta(days=(wd - today.weekday()) % 7)


def parse_request(text: str, now: _dt.datetime, index: StationIndex | None = None,
                  *, intent_hint: str | None = None) -> tuple[dict[str, Any], ParseFacts]:
    """The rule parser: request text -> schema object (dates absolute) + facts.

    ``intent_hint`` parses only the time/day words (used for the AI's ``when_text`` cross-check)."""
    index = index or StationIndex()
    facts = ParseFacts(from_rules=True)
    today = now.date()
    low = unicodedata.normalize("NFC", text or "")[:2000]
    hits = index.find(low) if intent_hint is None else []
    facts.station_hits = hits
    rest = low
    for h in sorted(hits, key=lambda h: -h.start):
        rest = rest[: h.start] + " | " + rest[h.end:]
    unknown = None
    if not hits and intent_hint is None:
        m = re.search(r"\b(?i:start|starte|play|spiel|spiele|wake me with|schalte)\s+((?:[A-ZÄÖÜ][\w.&'’-]*\s*){1,4})", low)
        if m:
            words = m.group(1).split()
            stop = {"tomorrow", "today", "tonight", "morgen", "heute", "at", "um", "in", "on", "am", "every",
                    "jeden", "for", "für", "bis", "until"}
            kept = []
            for w in words:
                if w.lower() in stop:
                    break
                kept.append(w)
            if kept:
                unknown = " ".join(kept)
                cut = low.find(unknown)
                if cut >= 0:
                    rest = rest[:cut] + " | " + rest[cut + len(unknown):]
    t = _Text(_prepare(rest))
    obj = _empty()

    # -- relative start, durations, stop times, windows -----------------------------------------------
    rel = t.take(r"\bin (\d{1,4}) (" + _UNIT + r")\b(?! lang)")
    if rel:
        delta = _unit_minutes(int(rel.group(1)), rel.group(2))
        facts.exact_start = int(now.timestamp()) + delta * 60
    duration = None
    for pat in (r"\b(?:fuer|for) (\d{1,4}) (" + _UNIT + r")\b( lang)?",
                r"\b(\d{1,4}) (" + _UNIT + r") lang\b",
                r"\b(?:stop|stoppen|stops|aufhoeren|ends?)\s+(?:after|nach)\s+(\d{1,4}) (" + _UNIT + r")\b",
                r"\bnach (\d{1,4}) (" + _UNIT + r") (?:stoppen|aufhoeren|beenden|aus)\b"):
        m = t.take(pat)
        if m:
            duration = _unit_minutes(int(m.group(1)), m.group(2))
            break
    window = t.take(r"\b(?:zwischen|between|von|from) (\d{1,2})(?:[:.](\d{2}))?(?: uhr)? (?:und|and|bis|to|-) "
                    r"(\d{1,2})(?:[:.](\d{2}))?(?: uhr)?\b")
    stop_time = None
    if not window:
        m = t.take(r"\b(?:bis|until|till|til) (\d{1,2})(?:[:.](\d{2}))?(?: ?uhr)?\b")
        if m:
            stop_time = (int(m.group(1)), int(m.group(2) or 0), m.group(2) is None)

    # -- repeats ------------------------------------------------------------------------------------
    repeat, weekdays = None, None
    if t.take(r"\b(?:taeglich|jeden tag|every day|daily|everyday)\b"):
        repeat = "daily"
    elif t.take(r"\b(?:werktags|jeden werktag|an werktagen|montag bis freitag|every weekday|weekdays|"
                r"monday to friday|mondays to fridays)\b"):
        repeat = "weekdays"
    elif t.take(r"\b(?:am wochenende jeweils|jedes wochenende|jeden samstag und sonntag|samstags und sonntags|"
                r"every weekend|weekends|saturdays and sundays|on weekends)\b"):
        repeat = "weekends"
    else:
        m = t.take(r"\b(?:jeden|every)\s+((?:" + _WD_RE + r")s?(?:\s*(?:und|and|,)\s*(?:" + _WD_RE + r")s?)*)\b")
        if m is None:
            m = t.take(r"\b((?:" + _WD_RE + r")s(?:\s*(?:und|and|,)\s*(?:" + _WD_RE + r")s?)*)\b")
        if m:
            days = sorted({_WEEKDAYS[w.rstrip("s") if w.rstrip("s") in _WEEKDAYS else w]
                           for w in re.findall(_WD_RE, m.group(1))})
            if days:
                repeat, weekdays = "weekly", [DAY_CODES[d] for d in days]

    # -- days ---------------------------------------------------------------------------------------
    day_from = day_to = None
    weekday_said = None
    part = None
    r = week_ranges(today)
    m = t.take(r"\b(" + _WD_RE + r")(morgen|abend|nachmittag|nacht|vormittag)\b")
    if m:
        weekday_said = _WEEKDAYS[m.group(1)]
        part = {"morgen": "morning", "abend": "evening", "nachmittag": "afternoon", "nacht": "night",
                "vormittag": "morning"}[m.group(2)]
    if t.take(r"\b(?:uebermorgen|day after tomorrow)\b"):
        day_from = today + _dt.timedelta(days=2)
    elif t.take(r"\bmorgen (?:frueh|vormittag)\b"):
        day_from, part = today + _dt.timedelta(days=1), "morning"
    elif t.take(r"\bmorgen (?:abend)\b"):
        day_from, part = today + _dt.timedelta(days=1), "evening"
    elif t.take(r"\bmorgen (?:nachmittag)\b"):
        day_from, part = today + _dt.timedelta(days=1), "afternoon"
    elif t.take(r"\bmorgen (?:nacht)\b"):
        day_from, part = today + _dt.timedelta(days=1), "night"
    elif t.take(r"\b(?:morgen|tomorrow)\b"):
        day_from = today + _dt.timedelta(days=1)
    elif t.has(r"\b(?:heute|today|tonight)\b"):
        t.take(r"\b(?:heute|today)\b")
        day_from = today
    explicit_today = day_from == today
    m = t.take(r"\b(?:in den naechsten|in the next|the next|naechsten|next) (\d{1,2}) (?:tagen|tage|days)\b")
    if m:
        n = max(1, min(MAX_RANGE_DAYS, int(m.group(1))))
        day_from, day_to = today, today + _dt.timedelta(days=n - 1)
    m = t.take(r"\bin (\d{1,2}) (?:tagen|days)\b")
    if m:
        day_from = today + _dt.timedelta(days=int(m.group(1)))
    m = t.take(r"\b(?:naechste woche|next week)\s+(?:am\s+|on\s+)?(" + _WD_RE + r")\b")
    if m:
        day_from = r["next_week"][0] + _dt.timedelta(days=_WEEKDAYS[m.group(1)])
    if day_from is None and t.take(r"\b(?:naechste woche|next week|kommende woche)\b"):
        day_from, day_to = r["next_week"]
    if day_from is None and t.take(r"\b(?:diese woche|this week)\b"):
        day_from, day_to = r["this_week"]
    if day_from is None and t.take(r"\b(?:naechstes wochenende|next weekend|kommendes wochenende)\b"):
        day_from, day_to = r["next_weekend"]
    if day_from is None and t.take(r"\b(?:am wochenende|dieses wochenende|this weekend|at the weekend|"
                                   r"on the weekend|over the weekend|weekend|wochenende)\b"):
        day_from, day_to = r["this_weekend"]
    if weekday_said is None and day_from is None:
        m = t.take(r"\b(?:(?:am|on|next|naechsten|naechster|kommenden)\s+)?(" + _WD_RE + r")\b")
        if m:
            weekday_said = _WEEKDAYS[m.group(1)]

    # -- day parts ----------------------------------------------------------------------------------
    pm_qualifier = am_qualifier = False
    for pat, name in _PART_WORDS:
        if t.has(pat):
            m = t.take(pat)
            if part is None:
                part = name
            if m and m.group(0).strip() in ("tonight", "heute abend", "heute nacht", "heute nachmittag") \
                    and day_from is None and weekday_said is None:
                day_from = today
                explicit_today = True
    if part is not None:
        pm_qualifier = _PARTS[part][2]
        am_qualifier = part == "morning"

    # -- clock time ---------------------------------------------------------------------------------
    clock: tuple[int, int] | None = None
    bare = False
    for pat, kind in (
        (r"\bhalb (\d{1,2})\b", "halb"), (r"\bviertel nach (\d{1,2})\b", "q_past"),
        (r"\bviertel vor (\d{1,2})\b", "q_to"), (r"\bdreiviertel (\d{1,2})\b", "q_to"),
        (r"\bviertel (\d{1,2})\b", "q_east"), (r"\bhalf past (\d{1,2})\b", "half_past"),
        (r"\bquarter past (\d{1,2})\b", "q_past"), (r"\bquarter to (\d{1,2})\b", "q_to"),
    ):
        m = t.take(pat)
        if m:
            h = int(m.group(1))
            clock = {"halb": (h - 1, 30), "q_past": (h, 15), "q_to": (h - 1, 45), "q_east": (h - 1, 15),
                     "half_past": (h, 30)}[kind]
            break
    meridiem = None
    if clock is None:
        m = t.take(r"\b(\d{1,2})[:.h](\d{2})\s*(am|pm|uhr)?\b(?!\s+(?:" + _WD_RE + r"|wochenende))")
        if m:
            clock, meridiem = (int(m.group(1)), int(m.group(2))), m.group(3)
    if clock is None:
        m = t.take(r"\b(\d{1,2}) uhr (\d{2})\b")
        if m:
            clock = (int(m.group(1)), int(m.group(2)))
    if clock is None:
        m = t.take(r"\b(\d{1,2})\s*(am|pm|a\.m\.|p\.m\.)(?!\w)(?!\s+(?:" + _WD_RE + r"|wochenende|abend|morgen))")
        if m:
            clock, meridiem = (int(m.group(1)), 0), m.group(2)[0] + "m"
    if clock is None:
        m = t.take(r"\b(\d{1,2}) (?:uhr|o'?clock)\b")
        if m:
            clock, bare = (int(m.group(1)), 0), True
    if clock is None:
        m = t.take(r"\b(?:um|at|gegen|ab|around)\s+(\d{1,2})\b(?!\s*(?:" + _UNIT + r"|tagen|days)\b)")
        if m:
            clock, bare = (int(m.group(1)), 0), True
    if clock is None and t.take(r"\b(?:mitternacht|midnight)\b"):
        clock, facts.midnight = (0, 0), True
    if clock is None and t.take(r"\b(?:um|at)\s+(?:mittag|noon|midday)\b"):
        clock = (12, 0)
    if clock is not None:
        h, mi = clock
        if meridiem == "pm" and 1 <= h <= 11:
            h += 12
        elif meridiem == "am" and h == 12:
            h = 0
        elif meridiem is None and pm_qualifier and 1 <= h <= 11 and not (part == "night" and h < 8):
            h += 12
        if h == 24:
            h = 0
        bare = bare and meridiem is None and not pm_qualifier and not am_qualifier
        if not (0 <= h <= 23 and 0 <= mi <= 59):
            clock = None
        else:
            clock = (h, mi)
    facts.bare_hour = bool(clock and bare and 1 <= clock[0] <= 11)

    # weekday words: the next occurrence; today only while the asked time / window is still ahead
    if weekday_said is not None and day_from is None:
        d = _next_weekday(today, weekday_said)
        if d == today:
            end_hm = clock or (_hm(_PARTS[part][1]) if part else None)
            if part == "night":
                end_hm = None
            if end_hm is not None:
                end_epoch = resolve_local(today, end_hm[0], end_hm[1], now.tzinfo)
                if end_epoch <= now.timestamp() + (60 if clock else 0):
                    d = today + _dt.timedelta(days=7)
        day_from = d

    # -- assemble -----------------------------------------------------------------------------------
    if hits:
        obj["stations"] = [h.said for h in hits]
    elif unknown:
        obj["stations"] = [unknown]
    obj["day_from"] = day_from.isoformat() if day_from else None
    if day_from and day_to is None and repeat is None:
        day_to = day_from
    obj["day_to"] = day_to.isoformat() if day_to else None
    obj["repeat"] = repeat
    obj["weekdays"] = weekdays
    obj["duration_min"] = duration if duration and 1 <= duration <= MAX_DURATION else None
    when = " ".join(w for _p, w in sorted(t.when))[:120]
    obj["when_text"] = when or None

    keywords, genres = _keywords(rest)
    has_station = bool(hits) or unknown is not None
    has_time = clock is not None or facts.exact_start is not None or repeat is not None or window is not None
    has_dayish = day_from is not None or part is not None or window is not None
    folded = fold_de(low)
    if intent_hint is not None:
        intent = intent_hint
    elif _LIST_RE.search(folded):
        intent = "list_schedules"
    elif _DELETE_RE.search(folded):
        intent = "delete_schedule"
    elif _MODIFY_RE.search(folded) and (has_station or has_time or has_dayish or duration):
        intent = "modify_schedule"
    elif (_SCHEDULE_VERBS.search(folded) and has_time) or (
            has_station and has_time and not _SEARCH_TRIGGERS.search(folded) and not genres
            and not folded.lstrip().startswith(("was ", "wann ", "what", "when", "which", "welche"))):
        intent = "schedule_start"
    elif (_SEARCH_TRIGGERS.search(folded) and (has_station or has_dayish or genres)) or (
            genres and (has_station or has_dayish)):
        intent = "search_programmes"
    else:
        intent = "unclear"
    obj["intent"] = intent
    if intent == "unclear":
        return _empty(), facts

    if intent == "search_programmes":
        obj["repeat"] = obj["weekdays"] = obj["duration_min"] = None
        if window:
            a = (int(window.group(1)), int(window.group(2) or 0))
            b = (int(window.group(3)), int(window.group(4) or 0))
            obj["time_from"], obj["time_to"] = _fmt_hm(*a), _fmt_hm(*b)
        elif clock is not None:
            obj["time_from"] = _fmt_hm(*clock)
        elif part is not None:
            obj["time_from"], obj["time_to"] = _PARTS[part][0], _PARTS[part][1]
            if part == "night" and day_from is not None:
                obj["day_to"] = (_date(obj["day_to"]) or day_from + _dt.timedelta(days=0)).isoformat()
                if obj["day_to"] == obj["day_from"]:
                    obj["day_to"] = (day_from + _dt.timedelta(days=1)).isoformat()
        obj["keywords"] = keywords or None
        obj["genres"] = genres or None
        return obj, facts

    if intent == "list_schedules":
        obj["stations"] = obj["stations"] if hits else None
        obj["repeat"] = obj["weekdays"] = obj["duration_min"] = None
        if clock:
            obj["time_from"] = _fmt_hm(*clock)
        return obj, facts

    # starts: schedule / delete / modify ("von 7 bis 9" = start 07:00, stop 09:00)
    if window is not None and clock is None:
        clock = (int(window.group(1)), int(window.group(2) or 0))
        stop_time = (int(window.group(3)), int(window.group(4) or 0), window.group(4) is None)
        if 0 <= clock[0] <= 23 and clock[1] <= 59:
            obj["when_text"] = obj["when_text"] or window.group(0).strip()
        else:
            clock = None
    if clock is not None:
        obj["time_from"] = _fmt_hm(*clock)
    if facts.exact_start is not None:
        local = _dt.datetime.fromtimestamp(facts.exact_start, now.tzinfo)
        obj["day_from"] = obj["day_to"] = local.date().isoformat()
        obj["time_from"] = local.strftime("%H:%M")
    if stop_time is not None:
        obj["time_to"] = _fmt_hm(stop_time[0], stop_time[1])
        facts_stop_bare = stop_time[2] and 1 <= stop_time[0] <= 12
        if facts_stop_bare and obj["time_from"]:
            obj["time_to"] = _pick_stop(obj["time_from"], stop_time[0], stop_time[1])
    if intent == "schedule_start":
        if obj["repeat"] is None:
            obj["repeat"] = "once"
        if facts.midnight and day_from is None:
            obj["day_from"] = obj["day_to"] = None      # resolved as the next 00:00
    else:
        ref = None
        if hits:
            ref = hits[0].said
        else:
            m = re.search(r"\b(?:start|termin|schedule|wecker)\w*\s+(.+)$", low, re.IGNORECASE)
            if m:
                ref = m.group(1).strip(" ?.!")
            # "den Morning-News-Start": the words before "start" name the entry
            before = re.search(r"^(.*?)[\s-]*(?:start|termin|schedule|wecker)", text, re.IGNORECASE)
            if before and ref_words(before.group(1)):
                ref = " ".join(ref_words(before.group(1)))
        obj["schedule_ref"] = (ref or None) and ref[:120]
        if not explicit_today and day_from is None:
            obj["day_from"] = obj["day_to"] = None
    return obj, facts


def _pick_stop(start_hm: str, h: int, m: int) -> str:
    """A bare stop hour 1-12: the first of H:MM and (H+12):MM after the start."""
    s = _hm(start_hm)
    if s is None:
        return _fmt_hm(h, m)
    start_min = s[0] * 60 + s[1]
    for cand in (h % 24, (h + 12) % 24):
        if cand * 60 + m > start_min:
            return _fmt_hm(cand, m)
    return _fmt_hm(h, m)


def _keywords(text: str) -> tuple[list[str], list[str]]:
    """Content words (search topics) and the genres they map to (registry label keywords)."""
    from .programme import load_registry       # local import: programme imports nothing from here
    reg = load_registry()
    out: list[str] = []
    for m in re.finditer(r"[^\W\d_][\w'’-]*", text.lower()):
        tok = re.split(r"['’]", m.group(0))[0].strip("-")
        f = fold_de(tok)
        if len(f) < 3 or f in _STOP or f in _STOP_WEEKDAYS or re.fullmatch(r"[a-z]*\d+[a-z]*", f):
            continue
        for suffix in ("sendungen", "sendung", "programme", "programm", "sendungs"):
            if f.endswith(suffix) and len(f) > len(suffix) + 2:
                cut = len(tok) - (len(f) - len(f[: -len(suffix)]))
                tok = tok[:cut] if cut > 0 else tok
                f = fold_de(tok)
                if f.endswith("s") and len(f) > 6:
                    tok, f = tok[:-1], f[:-1]
                break
        stem = None
        af = _kfold(tok)
        for words in reg.genre_keywords.values():
            for wf in words:
                if af.startswith(wf) and len(wf) >= 3 and (stem is None or len(wf) > len(stem)):
                    stem = wf
        if stem is not None and stem != af:
            # "Hörspiele" -> "Hörspiel", "Krimis" -> "Krimi" (keep the user's spelling)
            tok = _respell(tok, stem)
        if tok and tok not in out:
            out.append(tok)
    out = out[:8]
    extra = []
    for kw in out:
        eq = _EQUIV.get(_kfold(kw))
        if eq and eq not in [_kfold(k) for k in out] + extra:
            extra.append(eq)
    keywords = (out + extra)[:8]
    genres: list[str] = []
    for kw in keywords:
        f = _kfold(kw)
        for genre, words in reg.genre_keywords.items():
            if genre not in genres and any(f.startswith(w) and len(w) >= 3 for w in words):
                genres.append(genre)
    return keywords, genres[:5]


def _kfold(text: str) -> str:
    """The registry's folding (accents dropped, ß -> ss): "Hörspiel" -> "horspiel"."""
    from .programme import fold
    return fold(text)


def _respell(tok: str, stem_folded: str) -> str:
    """The prefix of ``tok`` whose registry-folded form is ``stem_folded``."""
    for i in range(len(tok), 0, -1):
        if _kfold(tok[:i]) == stem_folded:
            return tok[:i]
    return tok


# --------------------------------------------------------------------------- resolver


@dataclass
class Resolved:
    """An intent with absolute values (local zone) and resolved stations."""
    intent: str
    fields: dict[str, Any]
    station_keys: list[str] | None = None          # None = no station said; [] = said but unknown
    ambiguous: bool = False
    candidates: list[list[str]] = field(default_factory=list)   # per said name
    start_utc: int | None = None
    assumed: list[str] = field(default_factory=list)
    error: str = ""                                 # time | past | duration | station


def resolve(obj: dict[str, Any], now: _dt.datetime, index: StationIndex | None = None,
            facts: ParseFacts | None = None) -> Resolved:
    index = index or StationIndex()
    facts = facts or ParseFacts()
    intent = obj.get("intent") if obj.get("intent") in INTENTS else "unclear"
    f = {k: obj.get(k) for k in FIELDS}
    res = Resolved(intent, f)
    if intent == "unclear":
        return res
    tz = now.tzinfo
    today = now.date()
    # stations
    names = f.get("stations") or []
    if names:
        keys: list[str] = []
        for i, name in enumerate(names):
            hit = facts.station_hits[i].keys if i < len(facts.station_hits) and facts.station_hits[i].said == name \
                else index.resolve_name(name)
            res.candidates.append(list(hit))
            if len(hit) > 1:
                res.ambiguous = True
            for k in hit:
                if k not in keys:
                    keys.append(k)
        res.station_keys = keys
    # ranges
    d_from, d_to = _date(f.get("day_from")), _date(f.get("day_to"))
    if d_from and d_to and d_to < d_from:
        d_to = d_from
    if d_from and d_to and (d_to - d_from).days >= MAX_RANGE_DAYS:
        d_to = d_from + _dt.timedelta(days=MAX_RANGE_DAYS - 1)
    f["day_from"] = d_from.isoformat() if d_from else None
    f["day_to"] = d_to.isoformat() if d_to else None
    if intent != "schedule_start":
        return res

    # -- a start: first fire instant -------------------------------------------------------------------
    repeat = f.get("repeat") if f.get("repeat") in REPEATS else "once"
    f["repeat"] = repeat
    hm = _hm(f.get("time_from"))
    now_ts = now.timestamp()
    if facts.exact_start is not None:
        if facts.exact_start <= now_ts + 30:
            res.error = "past"
            return res
        res.start_utc = facts.exact_start
        local = _dt.datetime.fromtimestamp(facts.exact_start, tz)
        f["day_from"] = f["day_to"] = local.date().isoformat()
        f["time_from"] = local.strftime("%H:%M")
        hm = (local.hour, local.minute)
    elif hm is None:
        res.error = "time"
        return res
    elif repeat == "once":
        day = d_from
        if day is None:
            day = today
            if resolve_local(day, *hm, tz) <= now_ts + 60:
                day = today + _dt.timedelta(days=1)
        start = resolve_local(day, *hm, tz)
        bare_ok = facts.bare_hour if facts.from_rules else True
        if start <= now_ts + 60 and d_from == today and 1 <= hm[0] <= 11 and bare_ok:
            later = resolve_local(day, hm[0] + 12, hm[1], tz)
            if later > now_ts + 60:
                hm = (hm[0] + 12, hm[1])
                start = later
                res.assumed.append("time_from")
                f["time_from"] = _fmt_hm(*hm)
        if start <= now_ts + 60:
            res.error = "past"
            return res
        if _dt.datetime.fromtimestamp(start, tz).strftime("%H:%M") != _fmt_hm(*hm):
            if "time_from" not in res.assumed:
                res.assumed.append("time_from")          # moved by a DST gap
        res.start_utc = start
        f["day_from"] = f["day_to"] = day.isoformat()
    else:
        if repeat == "weekly":
            wds = [DAY_CODES.index(w) for w in (f.get("weekdays") or []) if w in DAY_CODES]
            if not wds:
                res.error = "days"
                return res
            f["weekdays"] = [DAY_CODES[w] for w in sorted(set(wds))]
            allowed = set(wds)
        else:
            f["weekdays"] = None
            allowed = {"daily": set(range(7)), "weekdays": set(range(5)), "weekends": {5, 6}}[repeat]
        base = d_from if d_from and d_from >= today else today
        first = None
        for i in range(15):
            d = base + _dt.timedelta(days=i)
            if d.weekday() in allowed and resolve_local(d, *hm, tz) > now_ts + 60:
                first = d
                break
        if first is None:
            res.error = "time"
            return res
        res.start_utc = resolve_local(first, *hm, tz)
        f["day_from"], f["day_to"] = first.isoformat(), None
    # -- stop: duration <-> time_to ----------------------------------------------------------------------
    dur = f.get("duration_min")
    if isinstance(dur, bool) or not isinstance(dur, int):
        dur = None
    end_hm = _hm(f.get("time_to"))
    if dur is None and end_hm is not None:
        start_min = hm[0] * 60 + hm[1]
        end_min = end_hm[0] * 60 + end_hm[1]
        dur = end_min - start_min if end_min > start_min else end_min + 1440 - start_min
    if dur is not None:
        if not 1 <= dur <= MAX_DURATION:
            res.error = "duration"
            return res
        f["duration_min"] = dur
        total = hm[0] * 60 + hm[1] + dur
        f["time_to"] = _fmt_hm((total // 60) % 24, total % 60)
    else:
        f["duration_min"] = None
        f["time_to"] = None
    return res


def cross_check(ai: Resolved, when_text: str | None, now: _dt.datetime) -> list[str]:
    """Fields where the AI's result differs from the rule parser's reading of ``when_text``."""
    if not when_text or ai.intent in ("unclear", "list_schedules"):
        return []
    obj, facts = parse_request(when_text, now, intent_hint=ai.intent)
    rule = resolve(obj, now, facts=facts) if ai.intent == "schedule_start" else Resolved(ai.intent, obj)
    out = []
    for key in ("day_from", "time_from"):
        mine = rule.fields.get(key)
        if mine is not None and ai.fields.get(key) is not None and mine != ai.fields.get(key):
            out.append(key)
    return out
