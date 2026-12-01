"""Curated Maprisma Radio categories with tag normalization and diacritic folding."""

from __future__ import annotations

from dataclasses import dataclass

_DIACRITIC_MAP = str.maketrans({
    "á": "a", "à": "a", "â": "a", "ä": "a", "ã": "a", "å": "a", "ā": "a", "ą": "a",
    "é": "e", "è": "e", "ê": "e", "ë": "e", "ē": "e", "ę": "e", "ě": "e",
    "í": "i", "ì": "i", "î": "i", "ï": "i", "ī": "i",
    "ó": "o", "ò": "o", "ô": "o", "ö": "o", "õ": "o", "ø": "o", "ō": "o",
    "ú": "u", "ù": "u", "û": "u", "ü": "u", "ū": "u", "ů": "u",
    "ñ": "n", "ń": "n", "ň": "n",
    "ç": "c", "ć": "c", "č": "c",
    "ś": "s", "š": "s", "ş": "s",
    "ź": "z", "ż": "z", "ž": "z",
    "ł": "l", "ý": "y", "ÿ": "y", "ř": "r", "ť": "t", "ď": "d", "đ": "d",
    "ğ": "g", "ı": "i",
})


def normalize_search_text(text: str) -> str:
    """Lowercase and fold common Latin diacritics for search matching."""
    if not text:
        return ""
    return text.lower().replace("ß", "ss").translate(_DIACRITIC_MAP).strip()


@dataclass(frozen=True)
class RadioCategory:
    id: str
    label_key: str
    bit: int


CATEGORIES: tuple[RadioCategory, ...] = (
    RadioCategory("all", "All", 0),
    RadioCategory("news", "News", 1 << 0),
    RadioCategory("jazz", "Jazz", 1 << 1),
    RadioCategory("rock", "Rock", 1 << 2),
    RadioCategory("pop", "Pop", 1 << 3),
    RadioCategory("classical", "Classical", 1 << 4),
    RadioCategory("electronic", "Electronic", 1 << 5),
    RadioCategory("chill", "Chill & Lo-Fi", 1 << 6),
    RadioCategory("hiphop", "Hip-Hop & Soul", 1 << 7),
    RadioCategory("blues", "Blues", 1 << 8),
    RadioCategory("metal", "Metal", 1 << 9),
    RadioCategory("folk", "Folk & Country", 1 << 10),
    RadioCategory("world", "World & Latin", 1 << 11),
    RadioCategory("talk", "Talk & Culture", 1 << 12),
    RadioCategory("sports", "Sports", 1 << 13),
)

CATEGORY_BY_ID: dict[str, RadioCategory] = {c.id: c for c in CATEGORIES}


def category_from_id(cat_id: str | None) -> RadioCategory:
    return CATEGORY_BY_ID.get(cat_id or "all", CATEGORIES[0])


_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "news": (
        "news", "nachrichten", "info", "information", "actualite", "noticias",
        "notizie", "nieuws", "wiadomosci", "public radio", "npr", "bbc", "dlf",
        "deutschlandfunk", "breaking", "current affairs", "journal",
    ),
    "jazz": (
        "jazz", "smooth jazz", "bebop", "swing", "bossa", "fusion",
        "nu-jazz", "acid jazz", "big band", "dixieland",
    ),
    "rock": (
        "rock", "indie", "alternative", "punk", "grunge", "classic rock",
        "hard rock", "prog", "britpop", "garage", "post-rock", "shoegaze",
    ),
    "pop": (
        "pop", "top 40", "top40", "charts", "hits", "adult contemporary",
        "mainstream", "80s", "90s", "00s", "oldies", "disco",
    ),
    "classical": (
        "classical", "classic", "klassik", "classique", "clasica", "classica",
        "opera", "symphony", "baroque", "orchestra", "chamber", "piano",
        "violin", "choral",
    ),
    "electronic": (
        "electronic", "electro", "techno", "house", "trance", "edm", "dance",
        "club", "dnb", "drum and bass", "drum & bass", "dubstep", "synthwave",
        "minimal", "psytrance", "deep house", "idm", "breakbeat",
    ),
    "chill": (
        "chill", "lofi", "lo-fi", "ambient", "lounge", "downtempo", "relax",
        "meditation", "sleep", "study", "easy listening", "new age", "trip hop",
        "triphop", "spa",
    ),
    "hiphop": (
        "hiphop", "hip-hop", "hip hop", "rap", "rnb", "r&b", "soul", "funk",
        "urban", "motown", "groove", "trap", "neo-soul",
    ),
    "blues": (
        "blues", "rhythm and blues", "delta blues", "chicago blues", "boogie",
    ),
    "metal": (
        "metal", "heavy metal", "death metal", "black metal", "thrash", "doom",
        "metalcore", "hardcore",
    ),
    "folk": (
        "folk", "country", "americana", "bluegrass", "acoustic",
        "singer-songwriter", "schlager", "volksmusik", "chanson", "celtic",
    ),
    "world": (
        "world", "latin", "salsa", "reggae", "dub", "ska", "afrobeat", "africa",
        "arabic", "oriental", "bollywood", "indian", "kpop", "k-pop", "jpop",
        "j-pop", "flamenco", "fado", "cumbia", "samba", "tango", "mpb",
        "balkan", "greek", "turkish", "tropical", "caribbean",
    ),
    "talk": (
        "talk", "culture", "kultur", "podcast", "comedy", "spoken", "speech",
        "education", "science", "documentary", "audiobook", "literature",
        "interview", "debate", "community",
    ),
    "sports": (
        "sport", "sports", "football", "soccer", "basketball", "baseball",
        "hockey", "tennis", "f1", "racing",
    ),
}


def compute_category_mask(tags: list[str] | tuple[str, ...], name: str = "") -> int:
    mask = 0
    normalized_tags = [t for t in (normalize_search_text(x) for x in tags) if t]
    folded_name = normalize_search_text(name)

    for cat in CATEGORIES:
        if cat.bit == 0:
            continue
        keywords = _CATEGORY_KEYWORDS.get(cat.id, ())
        matched = False
        for tag in normalized_tags:
            for kw in keywords:
                if (
                    cat.id == "classical"
                    and kw == "classic"
                    and ("rock" in tag or "hits" in tag or "pop" in tag)
                ):
                    continue
                if (
                    tag == kw
                    or f" {kw}" in tag
                    or tag.startswith(f"{kw} ")
                    or (len(kw) >= 4 and kw in tag)
                ):
                    matched = True
                    break
            if matched:
                break
        if not matched and folded_name:
            for kw in keywords:
                if (
                    len(kw) >= 4
                    and not (cat.id == "classical" and kw == "classic")
                    and kw in folded_name
                ):
                    matched = True
                    break
        if matched:
            mask |= cat.bit
    return mask
