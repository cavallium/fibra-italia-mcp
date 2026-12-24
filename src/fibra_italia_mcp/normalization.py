"""Italian municipality, street, date, numeric, and civic-number normalization utilities."""

from __future__ import annotations

import datetime
import math
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

# Historic pre-2026 and 2026-reformed Sardegna province automotive sigle
SARDEGNA_PROV_SIGLE: frozenset[str] = frozenset(
    {"CA", "CI", "NU", "OG", "OR", "OT", "SS", "SU", "VS"}
)

# Canonical 11 historic + 2026 Sardegna province names (normalized lowercase ASCII)
SARDEGNA_PROVINCE_NAMES: frozenset[str] = frozenset(
    {
        "cagliari",
        "carbonia iglesias",
        "gallura nord est sardegna",
        "medio campidano",
        "nuoro",
        "ogliastra",
        "olbia tempio",
        "oristano",
        "sassari",
        "sud sardegna",
        "sulcis iglesiente",
    }
)

_ORDINAL_CHARS_RE = re.compile(r"[°ºª]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_FRATELLI_ABBREV_RE = re.compile(r"\bf\.?\s*lli\b")
_SS_SAINT_ABBREV_RE = re.compile(r"(?<![a-z0-9])s\.\s*s\.(?!\s*\d)(?![a-z0-9])")
_APOSTROPHE_CHARS: frozenset[str] = frozenset({"'", "\u2019", "\u2018", "`"})
_THOUSANDS_DOT_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+$")
_DASH_PLACEHOLDERS: frozenset[str] = frozenset(
    {"-", "--", "\u2014", "\u2013", "n/a", "null", "none"}
)

# Ordered longest/most-specific first so abbreviations don't collide.
# Highway DUG abbreviations (s.s./s.p./s.r./s.c.) require a route number or bare form
# so saint abbreviations like 'SS. Apostoli' / 'SS. Annunziata' are never rewritten.
_DUG_PREFIX_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^s\.?\s*s\.?(?=\s+\d|$)"), "strada statale "),
    (re.compile(r"^s\.?\s*p\.?(?=\s+\d|$)"), "strada provinciale "),
    (re.compile(r"^s\.?\s*r\.?(?=\s+\d|$)"), "strada regionale "),
    (re.compile(r"^s\.?\s*c\.?(?=\s+\d|$)"), "strada comunale "),
    (re.compile(r"^v\.?\s*le\.?(?:\s+|$)"), "viale "),
    (re.compile(r"^p\.?\s*zza\.?(?:\s+|$)"), "piazza "),
    (re.compile(r"^p\.?\s*za\.?(?:\s+|$)"), "piazza "),
    (re.compile(r"^p\.?\s*le\.?(?:\s+|$)"), "piazzale "),
    (re.compile(r"^p\.?\s*tta\.?(?:\s+|$)"), "piazzetta "),
    (re.compile(r"^c\.?\s*so\.?(?:\s+|$)"), "corso "),
    (re.compile(r"^l\.?\s*go\.?(?:\s+|$)"), "largo "),
    (re.compile(r"^loc\.?(?:\s+|$)"), "localita "),
    (re.compile(r"^fraz\.?(?:\s+|$)"), "frazione "),
    (re.compile(r"^c\.?\s*da\.?(?:\s+|$)"), "contrada "),
    (re.compile(r"^b\.?\s*go\.?(?:\s+|$)"), "borgo "),
    (re.compile(r"^str\.?(?:\s+|$)"), "strada "),
    (re.compile(r"^vic\.?(?:\s+|$)"), "vicolo "),
    (re.compile(r"^sal\.(?:\s+|$)"), "salita "),
    (re.compile(r"^trav\.?(?:\s+|$)"), "traversa "),
    (re.compile(r"^l\.?\s*mare\.?(?:\s+|$)"), "lungomare "),
    (re.compile(r"^lung\.(?:\s+|$)"), "lungomare "),
    (re.compile(r"^v\.(?:\s+|$)"), "via "),
)

_VIA_HIGHWAY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^via\s+s\.?\s*s\.?(?=\s+\d)"), "strada statale "),
    (re.compile(r"^via\s+s\.?\s*p\.?(?=\s+\d)"), "strada provinciale "),
    (re.compile(r"^via\s+s\.?\s*r\.?(?=\s+\d)"), "strada regionale "),
    (re.compile(r"^via\s+s\.?\s*c\.?(?=\s+\d)"), "strada comunale "),
)

_CANONICAL_DUG_PREFIXES: tuple[str, ...] = (
    "strada statale",
    "strada provinciale",
    "strada regionale",
    "strada comunale",
    "circonvallazione",
    "sottoportico",
    "lungotevere",
    "fondamenta",
    "campiello",
    "lungomare",
    "piazzetta",
    "lungarno",
    "piazzale",
    "galleria",
    "localita",
    "frazione",
    "contrada",
    "traversa",
    "salizada",
    "sestiere",
    "rio tera",
    "riviera",
    "piazza",
    "strada",
    "vicolo",
    "salita",
    "viale",
    "corso",
    "largo",
    "borgo",
    "campo",
    "calle",
    "corte",
    "riva",
    "via",
)

_NUMBERED_HIGHWAY_DUGS: frozenset[str] = frozenset(
    {
        "strada statale",
        "strada provinciale",
        "strada regionale",
        "strada comunale",
    }
)

# Strictly Italian prepositions and articles — never strip distinctive toponym words
# like san/santa/don/monte/ponte.
_STREET_STOP_WORDS: frozenset[str] = frozenset(
    {
        "di",
        "da",
        "del",
        "della",
        "dello",
        "dei",
        "degli",
        "delle",
        "de",
        "d",
        "in",
        "a",
        "al",
        "alla",
        "alle",
        "ai",
        "agli",
        "il",
        "lo",
        "la",
        "i",
        "gli",
        "le",
        "l",
    }
)

_ITALIAN_MONTHS: frozenset[str] = frozenset(
    {
        "gennaio",
        "febbraio",
        "marzo",
        "aprile",
        "maggio",
        "giugno",
        "luglio",
        "agosto",
        "settembre",
        "ottobre",
        "novembre",
        "dicembre",
    }
)

_PRECEDING_ARTICLE_PREPOSITIONS: frozenset[str] = frozenset(
    {
        "tra",
        "fra",
        "sotto",
        "sopra",
        "lungo",
        "dietro",
        "per",
        "verso",
        "contro",
        "dopo",
        "presso",
        "oltre",
        "su",
        "con",
        "senza",
        "in",
    }
)

_REGAL_NAMES_FOR_ROMAN_I: frozenset[str] = frozenset(
    {
        "umberto",
        "emanuele",
        "pio",
        "carlo",
        "leone",
        "giovanni",
        "paolo",
        "vittorio",
        "ferdinando",
        "federico",
        "napoleone",
        "enrico",
        "gregorio",
        "benedetto",
        "innocenzo",
        "clemente",
        "francesco",
        "amedeo",
        "filippo",
        "luigi",
        "pietro",
        "nicola",
        "alessandro",
        "alfonso",
        "giacomo",
        "guglielmo",
        "lorenzo",
        "martino",
        "ottone",
        "roberto",
        "ruggero",
        "stefano",
        "urbano",
        "sisto",
        "papa",
        "re",
    }
)

_SUBSET_BLOCKING_TOKENS: frozenset[str] = frozenset(
    {
        "nuova",
        "nuovo",
        "vecchia",
        "vecchio",
        "antica",
        "antico",
        "nord",
        "sud",
        "est",
        "ovest",
        "alta",
        "alto",
        "bassa",
        "basso",
        "interna",
        "esterna",
        "laterale",
        "libera",
        "porta",
        "ponte",
        "monte",
        "san",
        "santa",
        "santo",
        "santi",
        "sant",
        "s",
        "ss",
        "santissimo",
        "santissima",
        "santissimi",
        "santissime",
        "e",
        "ed",
        "da",
        "di",
        "del",
        "della",
        "dello",
        "delle",
        "dei",
        "degli",
        "al",
        "alla",
        "alle",
        "ai",
        "agli",
        "in",
        "per",
        "su",
        "sul",
        "sulla",
        "tra",
        "fra",
    }
)

_SINGLE_LETTER_ROMAN: frozenset[str] = frozenset({"i", "v", "x"})
_SAINT_SINGULAR_FULL: frozenset[str] = frozenset({"san", "santa", "santo", "sant"})
_SAINT_PLURAL_FULL: frozenset[str] = frozenset(
    {"santi", "santissimo", "santissima", "santissimi", "santissime"}
)
_PATRONYMIC_PREPOSITIONS: frozenset[str] = frozenset({"da", "di", "de", "del", "della"})

_ROMAN_TO_ARABIC: dict[str, str] = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
    "xi": "11",
    "xii": "12",
    "xiii": "13",
    "xiv": "14",
    "xv": "15",
    "xvi": "16",
    "xvii": "17",
    "xviii": "18",
    "xix": "19",
    "xx": "20",
    "xxi": "21",
    "xxii": "22",
    "xxiii": "23",
    "xxiv": "24",
    "xxv": "25",
    "xxvi": "26",
    "xxvii": "27",
    "xxviii": "28",
    "xxix": "29",
    "xxx": "30",
    "xxxi": "31",
}
_ARABIC_TO_ROMAN: dict[str, str] = {v: k for k, v in _ROMAN_TO_ARABIC.items()}

_ITALIAN_DATE_WORDS_TO_ARABIC: dict[str, str] = {
    "primo": "1",
    "uno": "1",
    "due": "2",
    "tre": "3",
    "quattro": "4",
    "cinque": "5",
    "sei": "6",
    "sette": "7",
    "otto": "8",
    "nove": "9",
    "dieci": "10",
    "undici": "11",
    "dodici": "12",
    "tredici": "13",
    "quattordici": "14",
    "quindici": "15",
    "sedici": "16",
    "diciassette": "17",
    "diciotto": "18",
    "diciannove": "19",
    "venti": "20",
    "ventuno": "21",
    "ventidue": "22",
    "ventitre": "23",
    "ventiquattro": "24",
    "venticinque": "25",
    "ventisei": "26",
    "ventisette": "27",
    "ventotto": "28",
    "ventinove": "29",
    "trenta": "30",
    "trentuno": "31",
}

_PA_BOLZANO_ALIASES: frozenset[str] = frozenset(
    {
        "pa bolzano",
        "p a bolzano",
        "pa di bolzano",
        "p a di bolzano",
        "provincia autonoma di bolzano",
        "provincia autonoma bolzano",
        "provincia autonoma di bolzano alto adige",
        "provincia autonoma di bolzano bozen",
        "bolzano",
        "bozen",
        "bolzano bozen",
        "alto adige",
        "sudtirol",
        "alto adige sudtirol",
    }
)
_PA_TRENTO_ALIASES: frozenset[str] = frozenset(
    {
        "pa trento",
        "p a trento",
        "pa di trento",
        "p a di trento",
        "provincia autonoma di trento",
        "provincia autonoma trento",
        "trento",
        "trentino",
    }
)
_VALLE_DAOSTA_ALIASES: frozenset[str] = frozenset(
    {
        "val d aosta",
        "valle d aosta",
        "vallee d aoste",
        "valle d aosta vallee d aoste",
    }
)
_BILINGUAL_SINGLE_REGION_COMPOUNDS: frozenset[str] = frozenset(
    {
        "trentino alto adige sudtirol",
        "valle d aosta vallee d aoste",
        "bolzano bozen",
        "alto adige sudtirol",
        "provincia autonoma di bolzano bozen",
        "provincia autonoma di bolzano alto adige",
    }
)

_SNC_TOKENS: frozenset[str] = frozenset({"SNC", "SN", "SENZANUMERO", "SENZANUMEROCIVICO"})
_RED_TOKENS: frozenset[str] = frozenset({"R", "ROS", "ROSSO", "ROSSA"})
_BLACK_TOKENS: frozenset[str] = frozenset({"N", "NER", "NERO", "NERA"})
_LATIN_MULT_TOKENS: frozenset[str] = frozenset({"BIS", "TER", "QUATER", "QUINQUIES"})

_CIVIC_LEADING_LABEL_RE = re.compile(
    r"^(?:num\.?|nr\.?|n[°º]\.?|n\.?|civico\b|civ\.?|#)\s*",
    re.IGNORECASE,
)
_CIVIC_BASE_RE = re.compile(r"^(\d+)(.*)$", re.ASCII)
_CIVIC_SPLIT_RE = re.compile(r"[\s/.,-]+")
_CIVIC_EXP_TOKEN_RE = re.compile(r"^[A-Z0-9]+$", re.ASCII)
_VALID_CIVIC_EXPONENT_RE = re.compile(
    r"^(?:[A-Z]{1,2}|\d{1,3}|BIS|TER|QUATER|QUINQUIES|[A-Z]\d{1,2}|\d{1,2}[A-Z])$",
    re.ASCII,
)

_CAP_ONLY_RE = re.compile(r"^\d{5}$", re.ASCII)
_CAP_LOCALITY_RE = re.compile(r"^\d{5}\s+[^\d\s].*$")
_HYPHEN_CAP_TAIL_RE = re.compile(r"\s+[-\u2013\u2014]\s+\d{5}(?:\b.*)?$", re.ASCII)
_ALPHA_LOCALITY_RE = re.compile(r"^[^\d]+$")

_ISO_DATE_RE = re.compile(
    r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})"
    r"(?:[T\s](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-](\d{2}):?(\d{2}))?)?$",
    re.ASCII,
)
_SLASH_OR_DMY_DATE_RE = re.compile(
    r"^(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*([AP]M))?)?$",
    re.ASCII | re.IGNORECASE,
)

# Internal unit qualifier segments (e.g., "int. 3", "scala B", "piano 4", "piano 1°", "p.no 2")
# Dotted abbreviations require a literal trailing dot; dotless words (including "p.no") require
# mandatory whitespace so no two keyword prefixes can ever overlap on the same token.
# Unit values must be plausible short unit identifiers (digit-bearing, single letter,
# roman numeral, or Italian floor keyword) — never arbitrary multi-letter words.
_UNIT_DOTTED_KW = r"(?:int\.|sc\.|p\.no\.|pal\.|ed\.|p\.)"
_UNIT_WORD_KW = r"(?:int|interno|scala|piano|p\.no|palazzina|edificio|blocco)"
_UNIT_VALUE = (
    r"(?:"
    r"[A-Za-z]*\d[A-Za-z0-9/-]*[°ºª]?"
    r"|terra|rialzato|seminterrato|interrato|ammezzato|attico"
    r"|ii|iii|iv|vi|vii|viii|ix"
    r"|[A-Za-z]"
    r")(?![A-Za-z0-9])"
)
_UNIT_SEGMENT = rf"(?:{_UNIT_DOTTED_KW}\s*{_UNIT_VALUE}|{_UNIT_WORD_KW}\s+{_UNIT_VALUE})"
_UNIT_SEP = r"[,;\s]+(?:-\s+)?"
_UNIT_ONLY_RE = re.compile(
    rf"^{_UNIT_SEGMENT}(?:{_UNIT_SEP}{_UNIT_SEGMENT})*$",
    re.IGNORECASE,
)
_UNIT_CHAIN_RE = re.compile(
    rf"(?P<sep>{_UNIT_SEP})(?P<units>{_UNIT_SEGMENT}(?:{_UNIT_SEP}{_UNIT_SEGMENT})*)\s*$",
    re.IGNORECASE,
)
_TRAILING_UNIT_KEYWORD_RE = re.compile(
    r"(?:^|[\s,;])(?:int\.?|interno|sc\.|p\.no\.?|pal\.|ed\.|p\.)$",
    re.IGNORECASE,
)

_COLOR_WORD = r"(?:rosso|rossa|nero|nera|r|n)"
_LATIN_MULT = r"(?:bis|ter|quater|quinquies)"
_SNC_INLINE_PATTERN = r"s[./]?n(?:[./]?c)?\.?"

_PREFIX_ENDS_WITH_CIVIC_RE = re.compile(
    rf"(?:"
    rf"\d[A-Za-z0-9]*(?:\s*[/-]\s*[A-Za-z0-9]+)*"
    rf"(?:\s+(?:{_LATIN_MULT}(?:\s*[/-]\s*[A-Za-z0-9]+)?|[A-Za-z](?![A-Za-z])))?"
    rf"(?:\s+{_COLOR_WORD})?"
    rf"|\b{_SNC_INLINE_PATTERN}"
    rf")$",
    re.IGNORECASE,
)

# Conservative trailing civic token pattern (only used when civico is None)
_TRAILING_CIVICO_RE = re.compile(
    r"^(?P<street>.+?)\s+"
    r"(?:(?:num\.?|nr\.?|n[°º]\.?|n\.?|civico\b|civ\.?|#)\s*)?"
    r"(?P<civico>"
    rf"{_SNC_INLINE_PATTERN}"
    r"|\d+(?:"
    rf"(?:[A-Za-z]{{1,2}}(?![A-Za-z]))?(?:\s*[/-]\s*[A-Za-z0-9]+)+(?:\s+{_COLOR_WORD})?"
    rf"|\s*{_LATIN_MULT}(?:\s*[/-]\s*[A-Za-z0-9]+)?(?:\s+{_COLOR_WORD})?"
    rf"|\s+{_COLOR_WORD}"
    rf"|\s*[A-Za-z](?![A-Za-z])(?:\s+{_COLOR_WORD})?"
    r")?"
    r")$",
    re.IGNORECASE,
)

_KM_MARKER_RE = re.compile(r"\bkm\.?$", re.IGNORECASE)


class CivicKey(NamedTuple):
    """Canonical 3-tuple key for exact Italian civic number comparison."""

    base_number: str
    exponent: str = ""
    color: str = ""


@dataclass(frozen=True, slots=True)
class ParsedAddress:
    """Result of splitting and cleaning an Italian street address and civic number."""

    street: str
    civico: str | None
    civic_key: CivicKey | None
    unit_info: str | None = None


def is_env_truthy(name: str) -> bool:
    """Return True if the named env variable is set to a truthy flag ('1', 'true', 'yes')."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def is_ascii_digits(value: str) -> bool:
    """Return True if value is non-empty and consists strictly of ASCII digits 0-9."""
    return bool(value) and value.isascii() and value.isdigit()


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_text(text: str) -> str:
    """Strip ordinal markers & diacritics, lowercase, normalize punctuation, collapse spaces."""
    cleaned = _ORDINAL_CHARS_RE.sub(" ", text)
    cleaned = _strip_accents(cleaned).lower()
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def bilingual_name_variants(name: str) -> set[str]:
    """Return normalized full name plus any bilingual '/'-split normalized segments."""
    variants: set[str] = set()
    full = normalize_text(name)
    if full:
        variants.add(full)
    if "/" in name:
        for part in name.split("/"):
            norm_part = normalize_text(part)
            if norm_part:
                variants.add(norm_part)
    return variants


def canonicalize_region_name(regione: str) -> str:
    """Normalize an Italian region or autonomous province name to a canonical lowercase key."""
    norm = normalize_text(regione)
    if not norm:
        return ""
    if norm in _PA_BOLZANO_ALIASES:
        return "pa bolzano"
    if norm in _PA_TRENTO_ALIASES:
        return "pa trento"
    if norm == "trentino alto adige" or norm.startswith("trentino alto adige "):
        return "trentino alto adige"
    if norm in _VALLE_DAOSTA_ALIASES or norm.startswith("valle d aosta "):
        return "valle d aosta"
    return norm


def split_multi_region_text(raw: str) -> list[str]:
    """Split multi-region CSV cells (',', ';', '/') into deduplicated canonical region keys.

    Preserves bilingual slash-separated single region names (e.g. 'Trentino-Alto Adige/Südtirol',
    'Valle d'Aosta/Vallée d'Aoste', 'Bolzano/Bozen') without corrupting autonomous province keys.
    """
    keys: list[str] = []

    def _append(key: str) -> None:
        if key and key not in keys:
            keys.append(key)

    for chunk in re.split(r"[,;]+", raw):
        cleaned = chunk.strip()
        if not cleaned:
            continue
        if "/" not in cleaned:
            _append(canonicalize_region_name(cleaned))
            continue

        full_norm = normalize_text(cleaned)
        if full_norm in _BILINGUAL_SINGLE_REGION_COMPOUNDS:
            _append(canonicalize_region_name(cleaned))
            continue

        slash_parts = [part.strip() for part in cleaned.split("/") if part.strip()]
        part_keys = [canonicalize_region_name(part) for part in slash_parts]
        non_empty = [k for k in part_keys if k]
        if non_empty and len(set(non_empty)) == 1:
            _append(non_empty[0])
            continue

        for key in non_empty:
            _append(key)

    return keys


def parse_italian_float(
    value: Any,
    *,
    allow_thousands_dot: bool = True,
) -> float | None:
    """Parse an Italian-formatted number (comma decimal, optional thousands dots, %) to float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) else None

    s = str(value).strip()
    if not s or s.lower() in _DASH_PLACEHOLDERS:
        return None

    cleaned = s.replace("%", "").replace(" ", "").strip()
    if not cleaned:
        return None

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif allow_thousands_dot and _THOUSANDS_DOT_RE.fullmatch(cleaned):
        cleaned = cleaned.replace(".", "")

    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_italian_int(value: Any) -> int | None:
    """Parse an Italian-formatted integer (handling thousands dots, %, NaN/inf) to int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    parsed = parse_italian_float(value, allow_thousands_dot=True)
    if parsed is None:
        return None
    return round(parsed)


def canonicalize_wholesaler(name: str | None) -> str | None:
    """Normalize known Italian wholesale operator names (FiberCop, Open Fiber, Fastweb)."""
    if name is None:
        return None
    cleaned = " ".join(name.strip().split())
    if not cleaned or cleaned.lower() in _DASH_PLACEHOLDERS:
        return None
    low = cleaned.lower()
    if "fibercop" in low:
        return "FiberCop"
    if "open fiber" in low or "openfiber" in low:
        return "Open Fiber"
    if "fastweb" in low:
        return "Fastweb"
    return cleaned


def decode_csv_bytes(raw: bytes) -> str:
    """Decode CSV payload bytes as UTF-8 (stripping BOM) with cp1252 fallback."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def normalize_csv_headers(fieldnames: Sequence[str] | None) -> dict[str, str]:
    """Map normalized CSV header keys to original column names (preserving first match)."""
    if not fieldnames:
        return {}
    mapping: dict[str, str] = {}
    for field in fieldnames:
        if not field:
            continue
        norm = normalize_text(field)
        if norm and norm not in mapping:
            mapping[norm] = field
    return mapping


def _prepare_dug_text(street: str) -> str:
    """Lowercase, strip accents/ordinals, and expand DUG/highway/saint abbreviations."""
    prepared = _ORDINAL_CHARS_RE.sub(" ", street)
    prepared = _strip_accents(prepared).lower().strip()
    for pattern, replacement in _DUG_PREFIX_PATTERNS:
        if pattern.match(prepared):
            prepared = pattern.sub(replacement, prepared, count=1)
            break
    for pattern, replacement in _VIA_HIGHWAY_PATTERNS:
        if pattern.match(prepared):
            prepared = pattern.sub(replacement, prepared, count=1)
            break
    prepared = _SS_SAINT_ABBREV_RE.sub("ss ", prepared)
    return _FRATELLI_ABBREV_RE.sub("fratelli", prepared)


def normalize_dug_prefix(street: str) -> str:
    """Expand Italian DUG street-type abbreviations and normalize street text."""
    return normalize_text(_prepare_dug_text(street))


def normalize_street(street: str) -> str:
    """Canonical normalized form for Italian street names (DUG + text normalization)."""
    return normalize_dug_prefix(street)


def _split_dug_prefix(normalized_street: str) -> tuple[str, str]:
    """Split a canonical leading DUG prefix from an already-normalized street string."""
    for dug in _CANONICAL_DUG_PREFIXES:
        if normalized_street == dug:
            return dug, ""
        if normalized_street.startswith(f"{dug} "):
            return dug, normalized_street[len(dug) + 1 :].strip()
    return "", normalized_street


def _extract_body_token_flags(
    prepared: str,
    dug: str,
) -> tuple[frozenset[int], frozenset[int]]:
    """Return (dotted_indices, elided_indices) for body tokens in prepared street text."""
    dug_len = len(dug.split()) if dug else 0
    body_matches = list(_ALNUM_TOKEN_RE.finditer(prepared))[dug_len:]
    dotted: set[int] = set()
    elided: set[int] = set()
    n = len(prepared)
    for idx, match in enumerate(body_matches):
        end = match.end()
        if end < n:
            ch = prepared[end]
            if ch == ".":
                dotted.add(idx)
            elif ch in _APOSTROPHE_CHARS:
                elided.add(idx)
    return frozenset(dotted), frozenset(elided)


def _extract_dug_body_and_flags(
    street: str,
) -> tuple[str, str, frozenset[int], frozenset[int]]:
    prepared = _prepare_dug_text(street)
    normalized = normalize_text(prepared)
    if not normalized:
        return "", "", frozenset(), frozenset()
    dug, body = _split_dug_prefix(normalized)
    dotted, elided = _extract_body_token_flags(prepared, dug)
    return dug, body, dotted, elided


def extract_dug_and_body(street: str) -> tuple[str, str]:
    """Normalize a street name and return (canonical_dug, remaining_body)."""
    normalized = normalize_street(street)
    if not normalized:
        return "", ""
    return _split_dug_prefix(normalized)


def _is_contextual_single_letter_roman(tokens: list[str], idx: int) -> bool:
    """Return True if single-letter Roman token (i, v, x) is a date or trailing regal ordinal."""
    tok = tokens[idx]
    if tok == "i" and idx > 0 and tokens[idx - 1] in _PRECEDING_ARTICLE_PREPOSITIONS:
        return False
    if idx + 1 < len(tokens) and tokens[idx + 1] in _ITALIAN_MONTHS:
        return True
    return idx == len(tokens) - 1 and idx > 0 and tokens[idx - 1] in _REGAL_NAMES_FOR_ROMAN_I


def _is_spelled_date_number(tokens: list[str], idx: int) -> bool:
    """Return True if tokens[idx] is a spelled-out Italian day number preceding a month."""
    if tokens[idx] not in _ITALIAN_DATE_WORDS_TO_ARABIC:
        return False
    if idx + 1 < len(tokens) and tokens[idx + 1] in _ITALIAN_MONTHS:
        return True
    return idx + 2 < len(tokens) and tokens[idx + 1] == "di" and tokens[idx + 2] in _ITALIAN_MONTHS


def _normalize_street_tokens(tokens: list[str]) -> list[str]:
    """Normalize contextual Roman numerals and spelled-out date words to Arabic digits."""
    normalized: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok in _SINGLE_LETTER_ROMAN:
            normalized.append(
                _ROMAN_TO_ARABIC[tok] if _is_contextual_single_letter_roman(tokens, idx) else tok
            )
        elif tok in _ROMAN_TO_ARABIC:
            normalized.append(_ROMAN_TO_ARABIC[tok])
        elif _is_spelled_date_number(tokens, idx):
            normalized.append(_ITALIAN_DATE_WORDS_TO_ARABIC[tok])
        else:
            normalized.append(tok)
    return normalized


def _swap_numeral_tokens(tokens: list[str]) -> list[str]:
    """Swap Arabic (1..31) <-> Roman (I..XXXI) and spelled-out date words for fallback queries."""
    swapped: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok in _ARABIC_TO_ROMAN:
            swapped.append(_ARABIC_TO_ROMAN[tok])
        elif tok in _SINGLE_LETTER_ROMAN:
            swapped.append(
                _ROMAN_TO_ARABIC[tok] if _is_contextual_single_letter_roman(tokens, idx) else tok
            )
        elif tok in _ROMAN_TO_ARABIC:
            swapped.append(_ROMAN_TO_ARABIC[tok])
        elif _is_spelled_date_number(tokens, idx):
            swapped.append(_ITALIAN_DATE_WORDS_TO_ARABIC[tok])
        else:
            swapped.append(tok)
    return swapped


def _swap_spelled_date_to_roman(tokens: list[str]) -> list[str]:
    """Convert spelled-out Italian date words to Roman numerals (e.g. 'venti' -> 'xx')."""
    swapped: list[str] = []
    for idx, tok in enumerate(tokens):
        if _is_spelled_date_number(tokens, idx):
            arabic = _ITALIAN_DATE_WORDS_TO_ARABIC[tok]
            swapped.append(_ARABIC_TO_ROMAN.get(arabic, arabic))
        else:
            swapped.append(tok)
    return swapped


def _is_preserved_initial(
    idx: int,
    raw_tokens: list[str],
    *,
    dotted_indices: frozenset[int],
    elided_indices: frozenset[int],
    prev_kept_was_initial: bool,
) -> bool:
    tok = raw_tokens[idx]
    if len(tok) != 1 or not tok.isalpha() or idx in elided_indices:
        return False
    if idx in dotted_indices or (idx == 0 and len(raw_tokens) >= 2):
        return True
    return (
        prev_kept_was_initial
        and idx > 0
        and len(raw_tokens[idx - 1]) == 1
        and raw_tokens[idx - 1].isalpha()
    )


def _extract_core_tokens_with_indices(
    raw_tokens: list[str],
    norm_tokens: list[str],
    *,
    dotted_indices: frozenset[int] = frozenset(),
    elided_indices: frozenset[int] = frozenset(),
) -> tuple[list[str], list[int]]:
    """Strip prepositions/articles while preserving contextual Roman 'I'->'1' and initials."""
    kept_tokens: list[str] = []
    kept_indices: list[int] = []
    prev_kept_was_initial = False
    for idx, (raw_tok, norm_tok) in enumerate(zip(raw_tokens, norm_tokens, strict=True)):
        is_stop = norm_tok in _STREET_STOP_WORDS and not (raw_tok == "i" and norm_tok == "1")
        if is_stop and _is_preserved_initial(
            idx,
            raw_tokens,
            dotted_indices=dotted_indices,
            elided_indices=elided_indices,
            prev_kept_was_initial=prev_kept_was_initial,
        ):
            is_stop = False
        if not is_stop:
            kept_tokens.append(norm_tok)
            kept_indices.append(idx)
            prev_kept_was_initial = (
                len(raw_tok) == 1 and raw_tok.isalpha() and idx not in elided_indices
            )
        else:
            prev_kept_was_initial = False
    if not kept_tokens:
        return list(norm_tokens), list(range(len(norm_tokens)))
    return kept_tokens, kept_indices


def _strip_leading_given_initials(
    body_tokens: list[str],
    elided_indices: frozenset[int],
) -> list[str]:
    """Drop 1-2 leading single-letter given-name initials (never saint 's' or Roman dates)."""
    idx = 0
    while idx < min(2, len(body_tokens) - 1):
        tok = body_tokens[idx]
        is_single_alpha = len(tok) == 1 and tok.isalpha()
        is_roman_date = tok in _SINGLE_LETTER_ROMAN and _is_contextual_single_letter_roman(
            body_tokens, idx
        )
        if not is_single_alpha or tok == "s" or idx in elided_indices or is_roman_date:
            break
        idx += 1
    return body_tokens[idx:] if idx > 0 else []


def _expand_saint_variants(
    body_tokens: list[str],
    core_tokens: list[str],
    dug: str,
) -> list[str]:
    def _with_dug(text: str) -> str:
        return f"{dug} {text}".strip() if dug else text

    extras: list[str] = []
    if "ss" in body_tokens:
        extras.append(_with_dug(" ".join("santi" if t == "ss" else t for t in body_tokens)))
        extras.append(_with_dug(" ".join("santissima" if t == "ss" else t for t in body_tokens)))
        without_ss = [t for t in core_tokens if t != "ss"]
        if without_ss:
            extras.append(" ".join(without_ss))
            extras.append(_with_dug(" ".join(without_ss)))
    elif "s" in body_tokens:
        extras.append(_with_dug(" ".join("san" if t == "s" else t for t in body_tokens)))
        extras.append(_with_dug(" ".join("santa" if t == "s" else t for t in body_tokens)))
        extras.append(" ".join("san" if t == "s" else t for t in core_tokens))
    return extras


def _collect_street_query_candidates(
    dug: str,
    body_tokens: list[str],
    core_tokens: list[str],
    *,
    elided: frozenset[int],
    has_saint: bool,
) -> list[str]:
    def _with_dug(text: str) -> str:
        return f"{dug} {text}".strip() if dug else text

    candidates: list[str] = [_with_dug(" ".join(body_tokens))]
    candidates.extend(
        _with_dug(" ".join(alt))
        for alt in (_swap_numeral_tokens(body_tokens), _swap_spelled_date_to_roman(body_tokens))
        if alt != body_tokens
    )

    if has_saint:
        candidates.extend(_expand_saint_variants(body_tokens, core_tokens, dug))

    surname_tokens = _strip_leading_given_initials(body_tokens, elided)
    if surname_tokens:
        candidates.append(_with_dug(" ".join(surname_tokens)))
    if core_tokens != body_tokens:
        candidates.append(_with_dug(" ".join(core_tokens)))
    candidates.append(" ".join(core_tokens))
    if surname_tokens:
        candidates.append(" ".join(surname_tokens))

    swapped_core = _swap_numeral_tokens(core_tokens)
    if swapped_core != core_tokens:
        candidates.append(" ".join(swapped_core))
    return candidates


def generate_street_query_variants(street: str) -> list[str]:
    """Produce deduplicated fallback autocomplete queries for Italian streets.

    Caps at 4 variants normally, or 5 when saint abbreviation expansion ('S.'/'SS.') applies.
    """
    dug, body, dotted, elided = _extract_dug_body_and_flags(street)
    if not dug and not body:
        return []

    body_tokens = body.split()
    if not body_tokens:
        return [dug]

    has_saint = "ss" in body_tokens or "s" in body_tokens
    max_variants = 5 if has_saint else 4
    norm_tokens = _normalize_street_tokens(body_tokens)
    _, kept_indices = _extract_core_tokens_with_indices(
        body_tokens,
        norm_tokens,
        dotted_indices=dotted,
        elided_indices=elided,
    )
    core_tokens = [body_tokens[i] for i in kept_indices]

    variants: list[str] = []
    for candidate in _collect_street_query_candidates(
        dug, body_tokens, core_tokens, elided=elided, has_saint=has_saint
    ):
        cleaned = _WHITESPACE_RE.sub(" ", candidate).strip()
        if cleaned and cleaned not in variants:
            variants.append(cleaned)
            if len(variants) == max_variants:
                break
    return variants


def street_body_tokens(street: str) -> frozenset[str]:
    """Return distinctive body tokens after stripping DUG prefixes and prepositions/articles.

    Contextual Roman numerals (I..XXXI) and spelled-out date words are normalized to Arabic
    digits so 'Via XX Settembre', 'Via Venti Settembre', and 'Via 20 Settembre' share tokens.
    """
    _, body, dotted, elided = _extract_dug_body_and_flags(street)
    tokens = body.split()
    if not tokens:
        return frozenset()
    normalized_tokens = _normalize_street_tokens(tokens)
    core_tokens, _ = _extract_core_tokens_with_indices(
        tokens,
        normalized_tokens,
        dotted_indices=dotted,
        elided_indices=elided,
    )
    return frozenset(core_tokens)


def _is_trailing_regal_roman_only(raw_tokens: list[str], nums: set[str]) -> bool:
    """Return True if the sole numeric token in raw_tokens is a trailing Roman numeral suffix."""
    if len(raw_tokens) < 2 or len(nums) != 1:
        return False
    last_idx = len(raw_tokens) - 1
    last_raw = raw_tokens[last_idx]
    if last_raw in _SINGLE_LETTER_ROMAN:
        return (
            _is_contextual_single_letter_roman(raw_tokens, last_idx)
            and _ROMAN_TO_ARABIC[last_raw] in nums
        )
    return last_raw in _ROMAN_TO_ARABIC and _ROMAN_TO_ARABIC[last_raw] in nums


def _is_saint_abbrev_pair(a: str, b: str) -> bool:
    if (a == "s" and b in _SAINT_SINGULAR_FULL) or (b == "s" and a in _SAINT_SINGULAR_FULL):
        return True
    return (a == "ss" and b in _SAINT_PLURAL_FULL) or (b == "ss" and a in _SAINT_PLURAL_FULL)


def _is_given_initial_pair(a: str, b: str) -> bool:
    if len(a) == 1 and a.isalpha() and len(b) > 1 and b.isalpha():
        return b not in _SUBSET_BLOCKING_TOKENS and b[0] == a
    if len(b) == 1 and b.isalpha() and len(a) > 1 and a.isalpha():
        return a not in _SUBSET_BLOCKING_TOKENS and a[0] == b
    return False


def _score_abbrev_or_initial_tokens(tokens_a: list[str], tokens_b: list[str]) -> float:
    """Score equal-length token sequences differing only by saint abbrevs or leading initials."""
    if len(tokens_a) != len(tokens_b) or len(tokens_a) < 2:
        return 0.0

    suffix_len = 0
    while suffix_len < len(tokens_a) and tokens_a[-(suffix_len + 1)] == tokens_b[-(suffix_len + 1)]:
        suffix_len += 1

    has_exact = any(x == y for x, y in zip(tokens_a, tokens_b, strict=True))
    if has_exact and all(
        x == y or _is_saint_abbrev_pair(x, y) for x, y in zip(tokens_a, tokens_b, strict=True)
    ):
        return 0.95

    if suffix_len == 0:
        return 0.0
    prefix_len = len(tokens_a) - suffix_len
    if prefix_len > 2:
        return 0.0

    if all(
        x == y or _is_saint_abbrev_pair(x, y) or _is_given_initial_pair(x, y)
        for x, y in zip(tokens_a[:prefix_len], tokens_b[:prefix_len], strict=True)
    ):
        return 0.90
    return 0.0


def _score_strict_subset(
    *,
    smaller_core: list[str],
    smaller_raw: list[str],
    smaller_indices: list[int],
    larger_core: list[str],
    larger_raw: list[str],
    larger_indices: list[int],
    dug_req: str,
    dug_cand: str,
    regal_match: bool,
    jaccard: float,
) -> float:
    """Score a strict token subset, approving only genuine surname/regal/highway expansions."""
    if (
        regal_match
        and len(larger_core) == len(smaller_core) + 1
        and larger_core[:-1] == smaller_core
    ):
        return 0.75 + 0.20 * jaccard

    # Numbered highway route (e.g. 'SS 16' <-> 'Strada Statale 16 Adriatica')
    if (
        dug_req
        and dug_req == dug_cand
        and dug_req in _NUMBERED_HIGHWAY_DUGS
        and len(smaller_core) == 1
        and is_ascii_digits(smaller_core[0])
        and larger_core[:1] == smaller_core
    ):
        return 0.75 + 0.20 * jaccard

    # Legitimate omitted leading given name(s) before a surname:
    # smaller_core must be a contiguous suffix of larger_core, with 1-2 non-blocking prefix tokens
    # and no preposition/qualifier/toponymic word before the matched suffix (except an identical
    # patronymic preposition already present immediately before the suffix in smaller_raw).
    k = len(smaller_core)
    if len(larger_core) > k and larger_core[-k:] == smaller_core:
        prefix_core = larger_core[:-k]
        if 1 <= len(prefix_core) <= 2:
            suffix_start_raw_idx = larger_indices[-k]
            raw_before_suffix = larger_raw[:suffix_start_raw_idx]
            if (
                raw_before_suffix
                and raw_before_suffix[-1] in _PATRONYMIC_PREPOSITIONS
                and smaller_indices[0] > 0
                and smaller_raw[smaller_indices[0] - 1] == raw_before_suffix[-1]
            ):
                raw_before_suffix = raw_before_suffix[:-1]
            if not any(tok in _SUBSET_BLOCKING_TOKENS for tok in raw_before_suffix):
                return 0.75 + 0.20 * jaccard

    return 0.5 * jaccard


def _check_numeric_compatibility(
    req_raw: list[str],
    req_norm: list[str],
    cand_raw: list[str],
    cand_norm: list[str],
) -> tuple[bool, bool]:
    """Return (compatible, regal_match) enforcing strict numeric agreement across street tokens."""
    req_nums = {tok for tok in req_norm if any(ch.isdigit() for ch in tok)}
    cand_nums = {tok for tok in cand_norm if any(ch.isdigit() for ch in tok)}
    if req_nums == cand_nums:
        return True, False
    regal_match = (not cand_nums and _is_trailing_regal_roman_only(req_raw, req_nums)) or (
        not req_nums and _is_trailing_regal_roman_only(cand_raw, cand_nums)
    )
    return regal_match, regal_match


def _best_abbrev_score(
    req_norm: list[str],
    cand_norm: list[str],
    req_core: list[str],
    cand_core: list[str],
    *,
    regal_match: bool,
) -> float:
    score = max(
        _score_abbrev_or_initial_tokens(req_norm, cand_norm),
        _score_abbrev_or_initial_tokens(req_core, cand_core),
    )
    if not regal_match:
        return score
    for a, b in ((req_core, cand_core), (req_norm, cand_norm)):
        if len(b) == len(a) + 1 and is_ascii_digits(b[-1]):
            score = max(score, 0.95 * _score_abbrev_or_initial_tokens(a, b[:-1]))
        elif len(a) == len(b) + 1 and is_ascii_digits(a[-1]):
            score = max(score, 0.95 * _score_abbrev_or_initial_tokens(a[:-1], b))
    return score


def street_match_score(requested: str, candidate: str) -> float:
    """Compute Italian street match score in [0.0, 1.0] guarding against DUG and subset collisions.

    - Rejects conflicting non-empty DUG prefixes immediately with 0.0
      ('Via Roma' never matches 'Piazza Roma', 'Viale Roma', or 'Corso Roma').
    - Normalizes contextual Roman numerals (I..XXXI) and spelled-out date words to Arabic digits
      ('Via XX Settembre' == 'Via Venti Settembre' == 'Via 20 Settembre' -> 1.0).
    - Enforces numeric agreement so highway/date/regal numbers never cross-match
      ('Strada Statale 16' vs 'Strada Statale 18' -> 0.0, 'Umberto I' vs 'Umberto II' -> 0.0).
    - Supports Italian saint abbreviations ('S.'/'SS.'), leading given-name initials
      ('G. Garibaldi' <-> 'Giuseppe Garibaldi'), and patronymic surnames ('Da Vinci').
    - Allows strict subset matches only for genuine leading given-name omissions, trailing regal
      ordinals, or numbered highway route names — rejecting toponymic/qualifier false positives
      ('Via Milano' vs 'Via Giovanni da Milano', 'Via Roma' vs 'Via Roma Libera').
    """
    dug_req, body_req, req_dotted, req_elided = _extract_dug_body_and_flags(requested)
    dug_cand, body_cand, cand_dotted, cand_elided = _extract_dug_body_and_flags(candidate)
    if (not dug_req and not body_req) or (not dug_cand and not body_cand):
        return 0.0
    if dug_req == dug_cand and body_req == body_cand:
        return 1.0

    req_raw = body_req.split()
    cand_raw = body_cand.split()
    if (dug_req and dug_cand and dug_req != dug_cand) or not req_raw or not cand_raw:
        return 0.0

    req_norm = _normalize_street_tokens(req_raw)
    cand_norm = _normalize_street_tokens(cand_raw)
    compatible, regal_match = _check_numeric_compatibility(req_raw, req_norm, cand_raw, cand_norm)
    if not compatible:
        return 0.0

    req_core, req_indices = _extract_core_tokens_with_indices(
        req_raw,
        req_norm,
        dotted_indices=req_dotted,
        elided_indices=req_elided,
    )
    cand_core, cand_indices = _extract_core_tokens_with_indices(
        cand_raw,
        cand_norm,
        dotted_indices=cand_dotted,
        elided_indices=cand_elided,
    )
    ta = frozenset(req_core)
    tb = frozenset(cand_core)
    inter = ta & tb
    if not inter:
        return 0.0
    if ta == tb:
        return 1.0

    abbrev_score = _best_abbrev_score(
        req_norm, cand_norm, req_core, cand_core, regal_match=regal_match
    )
    if abbrev_score > 0.0:
        return abbrev_score

    jaccard = len(inter) / len(ta | tb)
    if ta < tb or tb < ta:
        if ta < tb:
            smaller = (req_core, req_raw, req_indices)
            larger = (cand_core, cand_raw, cand_indices)
        else:
            smaller = (cand_core, cand_raw, cand_indices)
            larger = (req_core, req_raw, req_indices)
        return _score_strict_subset(
            smaller_core=smaller[0],
            smaller_raw=smaller[1],
            smaller_indices=smaller[2],
            larger_core=larger[0],
            larger_raw=larger[1],
            larger_indices=larger[2],
            dug_req=dug_req,
            dug_cand=dug_cand,
            regal_match=regal_match,
            jaccard=jaccard,
        )
    return jaccard


def normalize_istat_code(code: str | int) -> str:
    """Normalize an Italian ISTAT municipality code to a 6-digit zero-padded ASCII string."""
    if isinstance(code, bool) or not isinstance(code, (str, int)):
        raise TypeError(f"ISTAT municipality code must be str or int, got {type(code).__name__}")
    if isinstance(code, int):
        if code < 0:
            raise ValueError(f"Invalid ISTAT municipality code: {code!r}")
        raw = str(code)
    else:
        raw = code.strip()
    if not is_ascii_digits(raw) or len(raw) > 6:
        raise ValueError(f"Invalid ISTAT municipality code: {code!r}")
    return raw.zfill(6)


def _resolve_dmy_order(
    first: int,
    second: int,
    *,
    year_len: int,
    ampm: str | None,
    prefer_day_first: bool | None,
) -> tuple[int, int]:
    """Return (month, day) honoring unambiguous bounds and Italian/US date conventions."""
    if first > 12 >= second:
        return second, first
    if second > 12 >= first:
        return first, second
    day_first = (
        prefer_day_first
        if prefer_day_first is not None
        else (False if ampm is not None else year_len == 4)
    )
    return (second, first) if day_first else (first, second)


def _is_valid_iso_time(match: re.Match[str]) -> bool:
    hour_s, minute_s, second_s, tz_h_s, tz_m_s = match.group(4, 5, 6, 7, 8)
    if hour_s is None:
        return True
    if not (0 <= int(hour_s) <= 23 and 0 <= int(minute_s) <= 59):
        return False
    if second_s is not None and not (0 <= int(second_s) <= 59):
        return False
    return tz_h_s is None or (0 <= int(tz_h_s) <= 23 and 0 <= int(tz_m_s) <= 59)


def _is_valid_dmy_time(match: re.Match[str]) -> bool:
    hour_s, minute_s, second_s, ampm = match.group(4, 5, 6, 7)
    if hour_s is None:
        return True
    hour = int(hour_s)
    hour_ok = 1 <= hour <= 12 if ampm is not None else 0 <= hour <= 23
    if not (hour_ok and 0 <= int(minute_s) <= 59):
        return False
    return second_s is None or 0 <= int(second_s) <= 59


def normalize_iso_date(
    value: str | None,
    *,
    prefer_day_first: bool | None = None,
) -> str | None:
    """Normalize ISO, AGCOM DD/MM/YYYY, BUL .NET AM/PM, and Connetti M/D/YY dates to YYYY-MM-DD.

    Returns:
        - Canonical 'YYYY-MM-DD' when parseable as a valid calendar date.
        - Stripped original string when non-empty and not parseable as a date.
        - None when value is None, empty/whitespace, or a placeholder token.
    """
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in _DASH_PLACEHOLDERS:
        return None

    iso_match = _ISO_DATE_RE.fullmatch(cleaned)
    if iso_match:
        if not _is_valid_iso_time(iso_match):
            return cleaned
        year, month, day = (
            int(iso_match.group(1)),
            int(iso_match.group(2)),
            int(iso_match.group(3)),
        )
    elif dmy_match := _SLASH_OR_DMY_DATE_RE.fullmatch(cleaned):
        if not _is_valid_dmy_time(dmy_match):
            return cleaned
        year_raw = dmy_match.group(3)
        year_num = int(year_raw)
        if len(year_raw) == 2:
            year = 2000 + year_num if year_num <= 79 else 1900 + year_num
        else:
            year = year_num
        month, day = _resolve_dmy_order(
            int(dmy_match.group(1)),
            int(dmy_match.group(2)),
            year_len=len(year_raw),
            ampm=dmy_match.group(7),
            prefer_day_first=prefer_day_first,
        )
    else:
        return cleaned

    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return cleaned


def _strip_trailing_unit_qualifiers(
    text: str, *, require_preceding_civic: bool
) -> tuple[str, str | None]:
    """Strip trailing internal unit qualifiers (int., scala, piano, palazzina, etc.)."""
    stripped = text.strip()
    if not stripped:
        return "", None

    pos = 0
    while True:
        match = _UNIT_CHAIN_RE.search(stripped, pos)
        if not match:
            return stripped, None

        prefix = stripped[: match.start()].strip()
        if not prefix:
            pos = match.start() + 1
            continue

        if require_preceding_civic:
            has_explicit_sep = "," in match.group("sep") or ";" in match.group("sep")
            prefix_ends_with_civic = bool(_PREFIX_ENDS_WITH_CIVIC_RE.search(prefix))
            if not (has_explicit_sep or prefix_ends_with_civic):
                pos = match.start() + 1
                continue

        units = _WHITESPACE_RE.sub(" ", match.group("units")).strip()
        return prefix.rstrip(",; ").strip(), units


def _parse_civic_remainder(remainder: str, raw_civico: str) -> tuple[str, str]:
    """Parse civic exponent tokens and optional red/black color suffix."""
    tokens = [tok for tok in _CIVIC_SPLIT_RE.split(remainder) if tok]
    if not tokens:
        return "", ""
    if any(not _CIVIC_EXP_TOKEN_RE.fullmatch(tok) for tok in tokens):
        raise ValueError(f"Invalid civic number: {raw_civico!r}")

    color = ""
    if tokens[-1] in _RED_TOKENS:
        color = "R"
        tokens.pop()
    elif tokens[-1] in _BLACK_TOKENS:
        color = "N"
        tokens.pop()

    if len(tokens) > 2:
        raise ValueError(f"Invalid civic number (too many exponent segments): {raw_civico!r}")

    normalized_tokens: list[str] = []
    for tok in tokens:
        if not _VALID_CIVIC_EXPONENT_RE.fullmatch(tok):
            raise ValueError(f"Invalid civic number (invalid exponent {tok!r}): {raw_civico!r}")
        normalized_tokens.append((tok.lstrip("0") or "0") if is_ascii_digits(tok) else tok)

    return "/".join(normalized_tokens), color


def normalize_civico(civico: str) -> CivicKey:
    """Parse an Italian civic number into a canonical 3-tuple CivicKey."""
    if not isinstance(civico, str):
        raise TypeError(f"Civic number must be a string, got {type(civico).__name__}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in civico):
        raise ValueError(f"Invalid civic number (control character): {civico!r}")

    cleaned, _ = _strip_trailing_unit_qualifiers(civico.strip(), require_preceding_civic=False)
    cleaned = _CIVIC_LEADING_LABEL_RE.sub("", cleaned).strip()
    cleaned = _strip_accents(cleaned).upper().strip()
    if not cleaned:
        raise ValueError(f"Invalid civic number: {civico!r}")

    if re.sub(r"[\s./-]+", "", cleaned) in _SNC_TOKENS:
        return CivicKey("SNC", "", "")

    match = _CIVIC_BASE_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid civic number: {civico!r}")

    base = match.group(1).lstrip("0")
    if not base:
        raise ValueError(f"Invalid civic number (civic number must be >= 1): {civico!r}")

    remainder = match.group(2).strip()
    if not remainder:
        return CivicKey(base, "", "")

    exponent, color = _parse_civic_remainder(remainder, civico)
    return CivicKey(base, exponent, color)


def _is_splittable_street_candidate(street_candidate: str) -> bool:
    """Return True if street_candidate has a valid body (alpha word or numbered highway route)."""
    dug, body = extract_dug_and_body(street_candidate)
    if not body:
        return False

    tokens = body.split()
    if any(any(ch.isalpha() for ch in token) for token in tokens):
        return True
    return dug in _NUMBERED_HIGHWAY_DUGS and any(is_ascii_digits(token) for token in tokens)


def _is_cap_segment(segment: str) -> bool:
    return bool(_CAP_ONLY_RE.fullmatch(segment) or _CAP_LOCALITY_RE.fullmatch(segment))


def _is_civic_suffix_segment(segment: str) -> bool:
    """Return True for standalone civic exponent/multiplier/color tokens ('A', 'BIS', 'ROSSO')."""
    cleaned = _strip_accents(segment).strip().upper()
    if not cleaned or not cleaned.isascii() or not cleaned.isalpha():
        return False
    return (
        len(cleaned) == 1
        or cleaned in _LATIN_MULT_TOKENS
        or cleaned in _RED_TOKENS
        or cleaned in _BLACK_TOKENS
    )


def _is_non_snc_alpha_locality(segment: str) -> bool:
    if not _ALPHA_LOCALITY_RE.fullmatch(segment):
        return False
    if _UNIT_ONLY_RE.fullmatch(segment) or _is_civic_suffix_segment(segment):
        return False
    compact = re.sub(r"[\s./-]+", "", _strip_accents(segment).upper())
    return compact not in _SNC_TOKENS


def _strip_trailing_cap_and_locality_segments(text: str) -> tuple[str, bool]:
    """Strip trailing comma-separated CAP/locality segments from pasted addresses.

    Returns (possibly_trimmed_text, saw_cap_segment).
    """
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if len(parts) < 2:
        return text, False

    trimmed = list(parts)
    saw_cap = False
    while len(trimmed) >= 2:
        last = trimmed[-1]
        if _is_cap_segment(last):
            saw_cap = True
            trimmed.pop()
        elif _is_non_snc_alpha_locality(last):
            trimmed.pop()
        else:
            break

    if len(trimmed) == len(parts):
        return text, False
    return ", ".join(trimmed), saw_cap


def _try_parse_comma_civico(
    candidate_text: str,
    *,
    _depth: int = 0,
) -> tuple[str, str, CivicKey] | None:
    """Parse comma-separated civic numbers and trailing comma-separated exponents/colors."""
    if "," not in candidate_text:
        return None
    left, right = candidate_text.rsplit(",", 1)
    left_s = left.strip()
    right_s = right.strip()
    if not left_s or not right_s or _is_cap_segment(right_s):
        return None

    if _depth < 2 and _is_civic_suffix_segment(right_s):
        base_parsed = _try_parse_inline_civico(left_s, _depth=_depth + 1)
        if base_parsed is not None:
            combined = f"{base_parsed[1]} {right_s}"
            try:
                combined_key = normalize_civico(combined)
            except ValueError:
                pass
            else:
                return base_parsed[0], combined, combined_key

    try:
        civic_key = normalize_civico(right_s)
    except ValueError:
        return None
    return left_s, _CIVIC_LEADING_LABEL_RE.sub("", right_s).strip(), civic_key


def _try_parse_inline_civico(
    candidate_text: str,
    *,
    _depth: int = 0,
) -> tuple[str, str, CivicKey] | None:
    """Attempt comma-based then whitespace-based inline civic splitting on candidate_text."""
    comma_parsed = _try_parse_comma_civico(candidate_text, _depth=_depth)
    if comma_parsed is not None:
        return comma_parsed

    match = _TRAILING_CIVICO_RE.match(candidate_text)
    if match:
        candidate_street = match.group("street").strip().rstrip(",").strip()
        candidate_civico = match.group("civico").strip()
        if (
            candidate_street
            and not _KM_MARKER_RE.search(candidate_street)
            and not _TRAILING_UNIT_KEYWORD_RE.search(candidate_street)
            and _is_splittable_street_candidate(candidate_street)
        ):
            try:
                civic_key = normalize_civico(candidate_civico)
            except ValueError:
                pass
            else:
                return candidate_street, candidate_civico, civic_key

    return None


def _try_parse_trimmed_comma_address(
    cleaned_street: str,
    unit_parts: list[str],
    unit_info: str | None,
) -> ParsedAddress | None:
    """Strip trailing comma CAP/locality segments and re-check trailing units + inline civico."""
    if "," not in cleaned_street:
        return None
    trimmed_street, saw_cap = _strip_trailing_cap_and_locality_segments(cleaned_street)
    if trimmed_street == cleaned_street:
        return None

    trimmed_street, trimmed_unit = _strip_trailing_unit_qualifiers(
        trimmed_street,
        require_preceding_civic=True,
    )
    trimmed_unit_info = "; ".join([*unit_parts, trimmed_unit]) if trimmed_unit else unit_info
    split_trimmed = _try_parse_inline_civico(trimmed_street)
    if split_trimmed is not None:
        return ParsedAddress(
            street=split_trimmed[0],
            civico=split_trimmed[1],
            civic_key=split_trimmed[2],
            unit_info=trimmed_unit_info,
        )
    if saw_cap:
        return ParsedAddress(
            street=trimmed_street,
            civico=None,
            civic_key=None,
            unit_info=trimmed_unit_info,
        )
    return None


def parse_address_and_civico(
    indirizzo: str,
    civico: str | None = None,
) -> ParsedAddress:
    """Clean internal unit qualifiers and conservatively split inline civic numbers."""
    raw_street = indirizzo.strip()
    cleaned_street, street_unit = _strip_trailing_unit_qualifiers(
        raw_street,
        require_preceding_civic=True,
    )

    unit_parts: list[str] = [street_unit] if street_unit else []

    if civico is not None and civico.strip():
        cleaned_civico, civico_unit = _strip_trailing_unit_qualifiers(
            civico.strip(),
            require_preceding_civic=False,
        )
        if civico_unit:
            unit_parts.append(civico_unit)
        cleaned_civico = _CIVIC_LEADING_LABEL_RE.sub("", cleaned_civico).strip()
        civic_key = normalize_civico(cleaned_civico)
        return ParsedAddress(
            street=cleaned_street,
            civico=cleaned_civico,
            civic_key=civic_key,
            unit_info="; ".join(unit_parts) if unit_parts else None,
        )

    hyphen_stripped = _HYPHEN_CAP_TAIL_RE.sub("", cleaned_street).strip()
    if hyphen_stripped and hyphen_stripped != cleaned_street:
        cleaned_street, extra_unit = _strip_trailing_unit_qualifiers(
            hyphen_stripped,
            require_preceding_civic=True,
        )
        if extra_unit:
            unit_parts.append(extra_unit)

    unit_info = "; ".join(unit_parts) if unit_parts else None

    trimmed_parsed = _try_parse_trimmed_comma_address(cleaned_street, unit_parts, unit_info)
    if trimmed_parsed is not None:
        return trimmed_parsed

    split_direct = _try_parse_inline_civico(cleaned_street)
    if split_direct is not None:
        return ParsedAddress(
            street=split_direct[0],
            civico=split_direct[1],
            civic_key=split_direct[2],
            unit_info=unit_info,
        )

    return ParsedAddress(
        street=cleaned_street,
        civico=None,
        civic_key=None,
        unit_info=unit_info,
    )


__all__ = [
    "SARDEGNA_PROVINCE_NAMES",
    "SARDEGNA_PROV_SIGLE",
    "CivicKey",
    "ParsedAddress",
    "bilingual_name_variants",
    "canonicalize_region_name",
    "canonicalize_wholesaler",
    "decode_csv_bytes",
    "extract_dug_and_body",
    "generate_street_query_variants",
    "is_ascii_digits",
    "is_env_truthy",
    "normalize_civico",
    "normalize_csv_headers",
    "normalize_dug_prefix",
    "normalize_iso_date",
    "normalize_istat_code",
    "normalize_street",
    "normalize_text",
    "parse_address_and_civico",
    "parse_italian_float",
    "parse_italian_int",
    "split_multi_region_text",
    "street_body_tokens",
    "street_match_score",
]
