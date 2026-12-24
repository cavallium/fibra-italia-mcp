"""Italian municipality, street, date, and civic-number normalization utilities."""

from __future__ import annotations

import datetime
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import NamedTuple

# Historic pre-2026 and 2026-reformed Sardegna province automotive sigle
SARDEGNA_PROV_SIGLE: frozenset[str] = frozenset(
    {"CA", "CI", "NU", "OG", "OR", "OT", "SS", "SU", "VS"}
)

_ORDINAL_CHARS_RE = re.compile(r"[°ºª]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")

# Ordered longest/most-specific first so abbreviations don't collide
_DUG_PREFIX_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^s\.?\s*s\.?(?:\s+|$)"), "strada statale "),
    (re.compile(r"^s\.?\s*p\.?(?:\s+|$)"), "strada provinciale "),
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

_CANONICAL_DUG_PREFIXES: tuple[str, ...] = (
    "strada statale",
    "strada provinciale",
    "strada regionale",
    "strada comunale",
    "circonvallazione",
    "lungotevere",
    "fondamenta",
    "lungomare",
    "lungarno",
    "piazzetta",
    "piazzale",
    "galleria",
    "localita",
    "frazione",
    "contrada",
    "traversa",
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

_SNC_TOKENS: frozenset[str] = frozenset({"SNC", "SN", "SENZANUMERO", "SENZANUMEROCIVICO"})
_RED_TOKENS: frozenset[str] = frozenset({"R", "ROS", "ROSSO", "ROSSA"})
_BLACK_TOKENS: frozenset[str] = frozenset({"N", "NER", "NERO", "NERA"})

_CIVIC_LEADING_LABEL_RE = re.compile(
    r"^(?:num\.?|n[°º]\.?|n\.?|civ\.?|#)\s*",
    re.IGNORECASE,
)
_CIVIC_BASE_RE = re.compile(r"^(\d+)(.*)$", re.ASCII)
_CIVIC_SPLIT_RE = re.compile(r"[\s/.,-]+")
_CIVIC_EXP_TOKEN_RE = re.compile(r"^[A-Z0-9]+$", re.ASCII)

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", re.ASCII)
_SLASH_OR_DMY_DATE_RE = re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})$", re.ASCII)

# Internal unit qualifier segments (e.g., "int. 3", "scala B", "piano 4", "piano 1°", "p.no 2")
# Dotted abbreviations require a literal dot; full words require mandatory whitespace.
# Unit values must be plausible short unit identifiers (digit-bearing, single letter,
# roman numeral, or Italian floor keyword) — never arbitrary multi-letter words.
_UNIT_DOTTED_KW = r"(?:int\.|sc\.|p\.no\.?|pal\.|ed\.|p\.)"
_UNIT_WORD_KW = r"(?:int|interno|scala|piano|palazzina|edificio|blocco)"
_UNIT_VALUE = (
    r"(?:"
    r"[A-Za-z0-9]*\d[A-Za-z0-9/-]*[°ºª]?"
    r"|terra|rialzato|seminterrato|interrato|ammezzato|attico"
    r"|ii|iii|iv|vi|vii|viii|ix"
    r"|[A-Za-z]"
    r")(?![A-Za-z0-9])"
)
_UNIT_SEGMENT = rf"(?:{_UNIT_DOTTED_KW}\s*{_UNIT_VALUE}|{_UNIT_WORD_KW}\s+{_UNIT_VALUE})"
_UNIT_CHAIN_RE = re.compile(
    rf"(?P<sep>[,;\s]+)(?P<units>{_UNIT_SEGMENT}(?:[,;\s]+{_UNIT_SEGMENT})*)\s*$",
    re.IGNORECASE,
)

_COLOR_WORD = r"(?:rosso|rossa|nero|nera|r|n)"
_LATIN_MULT = r"(?:bis|ter|quater|quinquies)"

_PREFIX_ENDS_WITH_CIVIC_RE = re.compile(
    rf"(?:"
    rf"\d[A-Za-z0-9/-]*"
    rf"(?:\s+(?:{_LATIN_MULT}|[A-Za-z](?![A-Za-z])))?"
    rf"(?:\s+{_COLOR_WORD})?"
    rf"|\bs\.?n\.?(?:c\.?)?"
    rf")$",
    re.IGNORECASE,
)

# Conservative trailing civic token pattern (only used when civico is None)
_TRAILING_CIVICO_RE = re.compile(
    r"^(?P<street>.+?)\s+"
    r"(?:(?:num\.?|n[°º]\.?|n\.?|civ\.?|#)\s*)?"
    r"(?P<civico>"
    r"s\.?n\.?c\.?"
    r"|s\.?n\.?"
    r"|\d+(?:"
    rf"(?:\s*/\s*[A-Za-z0-9]+)+(?:\s+{_COLOR_WORD})?"
    rf"|\s*-\s*[A-Za-z0-9]+(?:\s+{_COLOR_WORD})?"
    rf"|\s*{_LATIN_MULT}(?:\s+{_COLOR_WORD})?"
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


def normalize_dug_prefix(street: str) -> str:
    """Expand Italian DUG street-type abbreviations and normalize street text."""
    prepared = _ORDINAL_CHARS_RE.sub(" ", street)
    prepared = _strip_accents(prepared).lower().strip()
    for pattern, replacement in _DUG_PREFIX_PATTERNS:
        if pattern.match(prepared):
            prepared = pattern.sub(replacement, prepared, count=1)
            break
    return normalize_text(prepared)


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


def extract_dug_and_body(street: str) -> tuple[str, str]:
    """Normalize a street name and return (canonical_dug, remaining_body)."""
    normalized = normalize_street(street)
    if not normalized:
        return "", ""
    return _split_dug_prefix(normalized)


def _normalize_roman_tokens(tokens: list[str]) -> list[str]:
    """Convert isolated Roman numeral tokens (i..xxxi) to their Arabic equivalents."""
    return [_ROMAN_TO_ARABIC.get(tok, tok) for tok in tokens]


def _swap_numeral_tokens(tokens: list[str]) -> list[str]:
    """Swap Arabic (1..31) <-> Roman (i..xxxi) numeral tokens for autocomplete fallback queries."""
    swapped: list[str] = []
    for tok in tokens:
        if tok in _ARABIC_TO_ROMAN:
            swapped.append(_ARABIC_TO_ROMAN[tok])
        elif tok in _ROMAN_TO_ARABIC:
            swapped.append(_ROMAN_TO_ARABIC[tok])
        else:
            swapped.append(tok)
    return swapped


def generate_street_query_variants(street: str) -> list[str]:
    """Produce up to 4 deduplicated fallback autocomplete queries for Italian streets.

    Order:
    1. DUG-expanded canonical street (e.g. 'via dei calzaiuoli', 'via 20 settembre')
    2. Arabic <-> Roman numeral swap (e.g. 'via xx settembre', 'via 20 settembre')
    3. Preposition/article-stripped street (e.g. 'via calzaiuoli')
    4. Core body-only (and numeral-swapped body if space remains), capped at 4.
    """
    dug, body = extract_dug_and_body(street)
    if not dug and not body:
        return []

    variants: list[str] = []

    def _add(candidate: str) -> None:
        cleaned = _WHITESPACE_RE.sub(" ", candidate).strip()
        if cleaned and cleaned not in variants and len(variants) < 4:
            variants.append(cleaned)

    def _with_dug(text: str) -> str:
        return f"{dug} {text}".strip() if dug else text

    # 1. DUG-expanded full street
    _add(_with_dug(body))

    if not body:
        return variants

    body_tokens = body.split()

    # 2. Arabic <-> Roman numeral swap
    swapped_tokens = _swap_numeral_tokens(body_tokens)
    if swapped_tokens != body_tokens:
        _add(_with_dug(" ".join(swapped_tokens)))

    # 3. Preposition/article-stripped street
    core_tokens = [tok for tok in body_tokens if tok not in _STREET_STOP_WORDS]
    if not core_tokens:
        core_tokens = body_tokens
    if core_tokens != body_tokens:
        _add(_with_dug(" ".join(core_tokens)))

    # 4. Core body-only (without DUG)
    _add(" ".join(core_tokens))

    # Optional slot: swapped core body-only if room remains
    swapped_core = _swap_numeral_tokens(core_tokens)
    if swapped_core != core_tokens:
        _add(" ".join(swapped_core))

    return variants


def _body_tokens_from_parts(body: str) -> frozenset[str]:
    """Extract normalized body tokens (Roman->Arabic + stop-word stripping)."""
    tokens = body.split()
    if not tokens:
        return frozenset()
    normalized_tokens = _normalize_roman_tokens(tokens)
    distinctive = {tok for tok in normalized_tokens if tok not in _STREET_STOP_WORDS}
    return frozenset(distinctive if distinctive else normalized_tokens)


def street_body_tokens(street: str) -> frozenset[str]:
    """Return distinctive body tokens after stripping DUG prefixes and prepositions/articles.

    Isolated Roman numerals (I..XXXI) are normalized to Arabic digits so 'Via XX Settembre'
    and 'Via 20 Settembre' share identical body tokens.
    """
    _, body = extract_dug_and_body(street)
    if not body:
        return frozenset()
    return _body_tokens_from_parts(body)


def _is_trailing_regal_roman_only(raw_tokens: list[str], nums: set[str]) -> bool:
    """Return True if the sole numeric token in raw_tokens is a trailing Roman numeral suffix."""
    if len(raw_tokens) < 2 or len(nums) != 1:
        return False
    last_raw = raw_tokens[-1]
    return last_raw in _ROMAN_TO_ARABIC and _ROMAN_TO_ARABIC[last_raw] in nums


def street_match_score(requested: str, candidate: str) -> float:
    """Compute Italian street match score in [0.0, 1.0] guarding against DUG and numeral collisions.

    - Rejects conflicting non-empty DUG prefixes immediately with 0.0
      ('Via Roma' never matches 'Piazza Roma', 'Viale Roma', or 'Corso Roma').
    - Normalizes isolated Roman numerals (I..XXXI) to Arabic equivalents inside street body
      comparison ('Via XX Settembre' == 'Via 20 Settembre' -> 1.0).
    - Enforces numeric agreement so highway/date/regal numbers never cross-match
      ('Strada Statale 16' vs 'Strada Statale 18' -> 0.0, 'Umberto I' vs 'Umberto II' -> 0.0).
    """
    norm_req = normalize_street(requested)
    norm_cand = normalize_street(candidate)
    if not norm_req or not norm_cand:
        return 0.0
    if norm_req == norm_cand:
        return 1.0

    dug_req, body_req = _split_dug_prefix(norm_req)
    dug_cand, body_cand = _split_dug_prefix(norm_cand)
    if dug_req and dug_cand and dug_req != dug_cand:
        return 0.0

    req_raw = body_req.split()
    cand_raw = body_cand.split()
    if not req_raw or not cand_raw:
        return 0.0

    req_norm = _normalize_roman_tokens(req_raw)
    cand_norm = _normalize_roman_tokens(cand_raw)

    req_nums = {tok for tok in req_norm if any(ch.isdigit() for ch in tok)}
    cand_nums = {tok for tok in cand_norm if any(ch.isdigit() for ch in tok)}
    if req_nums != cand_nums:
        # Allow optional omitted trailing regal Roman suffix (e.g. 'Corso Umberto I' vs
        # 'Corso Umberto') when the other side has no numbers at all.
        regal_match = (not cand_nums and _is_trailing_regal_roman_only(req_raw, req_nums)) or (
            not req_nums and _is_trailing_regal_roman_only(cand_raw, cand_nums)
        )
        if not regal_match:
            return 0.0

    ta = _body_tokens_from_parts(body_req)
    tb = _body_tokens_from_parts(body_cand)
    if not ta or not tb:
        return 0.0

    inter = ta & tb
    if not inter:
        return 0.0

    jaccard = len(inter) / len(ta | tb)
    if ta == tb:
        return 1.0
    if ta.issubset(tb) or tb.issubset(ta):
        return 0.75 + 0.20 * jaccard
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


def normalize_iso_date(
    value: str | None,
    *,
    prefer_day_first: bool | None = None,
) -> str | None:
    """Normalize ISO, AGCOM DD/MM/YYYY, and Connetti US M/D/YY(YY) dates to YYYY-MM-DD.

    Returns:
        - Canonical 'YYYY-MM-DD' when parseable as a valid calendar date.
        - Stripped original string when non-empty and not parseable as a date.
        - None when value is None, empty/whitespace, or a dash placeholder.
    """
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned in {"-", "--", "\u2014", "\u2013"}:
        return None

    iso_match = _ISO_DATE_RE.fullmatch(cleaned)
    if iso_match:
        year, month, day = (
            int(iso_match.group(1)),
            int(iso_match.group(2)),
            int(iso_match.group(3)),
        )
        try:
            return datetime.date(year, month, day).isoformat()
        except ValueError:
            return cleaned

    dmy_match = _SLASH_OR_DMY_DATE_RE.fullmatch(cleaned)
    if dmy_match:
        first = int(dmy_match.group(1))
        second = int(dmy_match.group(2))
        year_raw = dmy_match.group(3)
        year = 2000 + int(year_raw) if len(year_raw) == 2 else int(year_raw)

        # Unambiguous bounds take precedence; otherwise honor prefer_day_first
        # (defaulting to Italian DD/MM/YYYY for 4-digit years and Connetti M/D/YY for 2-digit).
        if first > 12 >= second:
            day, month = first, second
        elif second > 12 >= first:
            month, day = first, second
        else:
            day_first = (len(year_raw) == 4) if prefer_day_first is None else prefer_day_first
            if day_first:
                day, month = first, second
            else:
                month, day = first, second

        try:
            return datetime.date(year, month, day).isoformat()
        except ValueError:
            return cleaned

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

    compact = re.sub(r"[\s./-]+", "", cleaned)
    if compact in _SNC_TOKENS:
        return CivicKey("SNC", "", "")

    match = _CIVIC_BASE_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid civic number: {civico!r}")

    base = match.group(1).lstrip("0") or "0"
    remainder = match.group(2).strip()
    if not remainder:
        return CivicKey(base, "", "")

    tokens = [tok for tok in _CIVIC_SPLIT_RE.split(remainder) if tok]
    if not tokens:
        return CivicKey(base, "", "")

    for tok in tokens:
        if not _CIVIC_EXP_TOKEN_RE.fullmatch(tok):
            raise ValueError(f"Invalid civic number: {civico!r}")

    color = ""
    if tokens[-1] in _RED_TOKENS:
        color = "R"
        tokens.pop()
    elif tokens[-1] in _BLACK_TOKENS:
        color = "N"
        tokens.pop()

    exponent = "/".join(tokens) if tokens else ""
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

    unit_parts: list[str] = []
    if street_unit:
        unit_parts.append(street_unit)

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

    # Case 1: Explicit comma separator (e.g., "Via 20 Settembre, 14")
    if "," in cleaned_street:
        left, right = cleaned_street.rsplit(",", 1)
        left_s = left.strip()
        right_s = right.strip()
        if left_s and right_s:
            try:
                civic_key = normalize_civico(right_s)
            except ValueError:
                pass
            else:
                return ParsedAddress(
                    street=left_s,
                    civico=_CIVIC_LEADING_LABEL_RE.sub("", right_s).strip(),
                    civic_key=civic_key,
                    unit_info="; ".join(unit_parts) if unit_parts else None,
                )

    # Case 2: Trailing civic token without comma
    match = _TRAILING_CIVICO_RE.match(cleaned_street)
    if match:
        candidate_street = match.group("street").strip().rstrip(",").strip()
        candidate_civico = match.group("civico").strip()
        if (
            candidate_street
            and not _KM_MARKER_RE.search(candidate_street)
            and _is_splittable_street_candidate(candidate_street)
        ):
            try:
                civic_key = normalize_civico(candidate_civico)
            except ValueError:
                pass
            else:
                return ParsedAddress(
                    street=candidate_street,
                    civico=candidate_civico,
                    civic_key=civic_key,
                    unit_info="; ".join(unit_parts) if unit_parts else None,
                )

    return ParsedAddress(
        street=cleaned_street,
        civico=None,
        civic_key=None,
        unit_info="; ".join(unit_parts) if unit_parts else None,
    )


__all__ = [
    "SARDEGNA_PROV_SIGLE",
    "CivicKey",
    "ParsedAddress",
    "extract_dug_and_body",
    "generate_street_query_variants",
    "is_ascii_digits",
    "is_env_truthy",
    "normalize_civico",
    "normalize_dug_prefix",
    "normalize_iso_date",
    "normalize_istat_code",
    "normalize_street",
    "normalize_text",
    "parse_address_and_civico",
    "street_body_tokens",
    "street_match_score",
]
