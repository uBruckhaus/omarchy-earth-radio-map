"""8-language built-in translation runtime (en, de, fr, es, it, pt, nl, pl)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .paths import config_dir, read_json_file, translations_dir

SUPPORTED_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English"),
    ("de", "Deutsch"),
    ("fr", "Français"),
    ("es", "Español"),
    ("it", "Italiano"),
    ("pt", "Português"),
    ("nl", "Nederlands"),
    ("pl", "Polski"),
)
SUPPORTED_CODES = frozenset(code for code, _ in SUPPORTED_LANGUAGES)
LANGUAGE_NAMES = dict(SUPPORTED_LANGUAGES)

_lang: str | None = None
_catalogs: dict[str, dict[str, str]] = {}


def system_language() -> str:
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = (os.environ.get(var) or "").strip()
        if not val or val in ("C", "POSIX"):
            continue
        code = val.split(".", 1)[0].split("_", 1)[0].split("-", 1)[0].lower()
        if code in SUPPORTED_CODES:
            return code
    return "en"


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, "English")


def resolve_language(setting: str | None) -> str:
    if setting and setting in SUPPORTED_CODES:
        return setting
    return system_language()


def configured_language() -> str:
    data = read_json_file(config_dir() / "settings.json")
    setting = data.get("language") if isinstance(data, dict) else None
    return resolve_language(setting if isinstance(setting, str) else None)


def set_language(code: str | None) -> str:
    global _lang
    _lang = resolve_language(code)
    return _lang


def current_language() -> str:
    global _lang
    if _lang is None:
        _lang = configured_language()
    return _lang


def _load_catalog(code: str) -> dict[str, str]:
    if code in _catalogs:
        return _catalogs[code]
    path: Path = translations_dir() / f"{code}.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            cleaned = {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
            _catalogs[code] = cleaned
            return cleaned
    except (OSError, ValueError):
        pass
    _catalogs[code] = {}
    return _catalogs[code]


def _(text: str) -> str:
    lang = current_language()
    if lang == "en":
        return _load_catalog("en").get(text, text)
    cat = _load_catalog(lang)
    if text in cat:
        return cat[text]
    return _load_catalog("en").get(text, text)


def N_(text: str) -> str:
    return text


def clear_cache() -> None:
    _catalogs.clear()
