"""Italian municipality, street, and civic-number normalization utilities."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import NamedTuple

# Historic pre-2026 and 2026-reformed Sardegna province automotive sigle
SARDEGNA_PROV_SIGLE: frozenset[str] = frozenset(
    {"CA", "CI", "NU", "OG", "OR", "OT", "SS", "SU", "VS"}
)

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

_STREET_STOP_TOKENS: frozenset[str] = frozenset(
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
        "san",
        "santa",
        "santo",
        "santi",
        "sant",
        "ss",
        "don",
        "fra",
        "padre",
        "monte",
        "ponte",
    }
)

_SNC_TOKENS: frozenset[str] = frozenset(
    {"SNC", "SN", "SENZANUMERO", "SENZANUMEROCIVICO"}
)
_RED_TOKENS: frozenset[str] = frozenset({"R", "ROS", "ROSSO", "ROSSA"})
_BLACK_TOKENS: frozenset[str] = frozenset({"N", "NER", "NERO", "NERA"})

_CIVIC_LEADING_LABEL_RE = re.compile(r"^(?:n\.?|n°|num\.?|civ\.?|#)\s*", re.IGNORECASE)
_CIVIC_BASE_RE = re.compile(r"^(\d+)(.*)$")
_CIVIC_SPLIT_RE = re.compile(r"[\s/.,-]+")

# Internal unit qualifier segments (e.g., "int. 3", "scala B", "piano 4", "p.no 2")
# Dotted abbreviations require a literal dot; full words require mandatory whitespace.
# Unit values must be plausible short unit identifiers (digit-bearing, single letter,
# roman numeral, or Italian floor keyword) — never arbitrary multi-letter words.
_UNIT_DOTTED_KW = r"(?:int\.|sc\.|p\.no\.?|pal\.|ed\.|p\.)"
_UNIT_WORD_KW = r"(?:int|interno|scala|piano|palazzina|edificio|blocco)"
_UNIT_VALUE = (
    r"(?:"
    r"[A-Za-z0-9]*\d[A-Za-z0-9/-]*"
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
_PREFIX_ENDS_WITH_CIVIC_RE = re.compile(
    r"(?:\d[A-Za-z0-9/-]*(?:\s+(?:bis|ter|quater|quinquies|rosso|rossa|nero|nera|r|n))?"
    r"|\bs\.?n\.?c\.?)$",
    re.IGNORECASE,
)

# Conservative trailing civic token pattern (only used when civico is None)
_TRAILING_CIVICO_RE = re.compile(
    r"^(?P<street>.+?)\s+"
    r"(?:(?:n\.?|n°|num\.?|civ\.?)\s*)?"
    r"(?P<civico>"
    r"s\.?n\.?c\.?"
    r"|\d+(?:"
    r"\s*/\s*[A-Za-z0-9]+(?:\s+(?:rosso|rossa|nero|nera|r|n))?"
    r"|\s*-\s*[A-Za-z0-9]+(?:\s+(?:rosso|rossa|nero|nera|r|n))?"
    r"|\s*(?:bis|ter|quater|quinquies)(?:\s+(?:rosso|rossa|nero|nera|r|n))?"
    r"|\s+(?:rosso|rossa|nero|nera|r|n)"
    r"|\s*[A-Za-z](?![A-Za-z])(?:\s+(?:rosso|rossa|nero|nera|r|n))?"
    r")?"
    r")$",
    re.IGNORECASE,
)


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


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_text(text: str) -> str:
    """Strip diacritics, lowercase, normalize apostrophes/punctuation, collapse spaces."""
    cleaned = _strip_accents(text).lower()
    cleaned = cleaned.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def normalize_dug_prefix(street: str) -> str:
    """Expand Italian DUG street-type abbreviations and normalize street text."""
    prepared = _strip_accents(street).lower().strip()
    prepared = prepared.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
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


def street_body_tokens(street: str) -> frozenset[str]:
    """Return distinctive body tokens after stripping DUG prefixes and Italian stop-particles.

    Falls back to full body tokens only if the street body consists exclusively of stop-words
    (e.g. 'Via San' or 'Via Monte').
    """
    normalized = normalize_street(street)
    if not normalized:
        return frozenset()
    _, body = _split_dug_prefix(normalized)
    tokens = body.split()
    if not tokens:
        return frozenset()
    distinctive = {tok for tok in tokens if tok not in _STREET_STOP_TOKENS}
    return frozenset(distinctive if distinctive else tokens)


def street_match_score(requested: str, candidate: str) -> float:
    """Compute Italian street match score in [0.0, 1.0] guarding against DUG/stop-word collisions.

    - Enforces exact equality on all numeric tokens in the street body so highway/date numbers
      never cross-match (e.g. 'Strada Statale 16' vs 'Strada Statale 18' -> 0.0).
    - Strips DUG prefixes and Italian stop-particles so 'Via San Marco' never matches
      'Via San Paolo' and 'Via del Corso' never matches 'Via del Campo'.
    """
    norm_req = normalize_street(requested)
    norm_cand = normalize_street(candidate)
    if not norm_req or not norm_cand:
        return 0.0
    if norm_req == norm_cand:
        return 1.0

    dug_req, body_req = _split_dug_prefix(norm_req)
    dug_cand, body_cand = _split_dug_prefix(norm_cand)
    req_all = body_req.split()
    cand_all = body_cand.split()
    if not req_all or not cand_all:
        return 0.0

    req_nums = {tok for tok in req_all if any(ch.isdigit() for ch in tok)}
    cand_nums = {tok for tok in cand_all if any(ch.isdigit() for ch in tok)}
    if req_nums != cand_nums:
        return 0.0

    ta = street_body_tokens(requested)
    tb = street_body_tokens(candidate)
    if not ta or not tb:
        return 0.0

    inter = ta & tb
    if not inter:
        return 0.0

    jaccard = len(inter) / len(ta | tb)
    if ta == tb:
        return 0.95 if (dug_req and dug_cand and dug_req != dug_cand) else 1.0
    if ta.issubset(tb) or tb.issubset(ta):
        return 0.75 + 0.20 * jaccard
    return jaccard


def token_overlap_score(a: str, b: str, *, street_mode: bool = False) -> float:
    """Compute Jaccard token overlap score in [0.0, 1.0] between two strings."""
    norm = normalize_street if street_mode else normalize_text
    na = norm(a)
    nb = norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta = set(na.split())
    tb = set(nb.split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def normalize_istat_code(code: str | int) -> str:
    """Normalize an Italian ISTAT municipality code to a 6-digit zero-padded string."""
    raw = str(code).strip()
    if not raw or not raw.isdigit() or len(raw) > 6:
        raise ValueError(f"Invalid ISTAT municipality code: {code!r}")
    return raw.zfill(6)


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
        raise ValueError(f"Civic number must be a string, got {type(civico).__name__}")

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

    color = ""
    if tokens[-1] in _RED_TOKENS:
        color = "R"
        tokens.pop()
    elif tokens[-1] in _BLACK_TOKENS:
        color = "N"
        tokens.pop()

    exponent = "/".join(tokens) if tokens else ""
    return CivicKey(base, exponent, color)


def _has_non_dug_alpha_word(street_candidate: str) -> bool:
    """Return True if street_candidate contains at least one alphabetic word beyond DUG prefix."""
    normalized = normalize_dug_prefix(street_candidate)
    if not normalized:
        return False

    remainder = normalized
    for dug in _CANONICAL_DUG_PREFIXES:
        if remainder == dug:
            return False
        if remainder.startswith(f"{dug} "):
            remainder = remainder[len(dug) + 1 :].strip()
            break

    return any(any(ch.isalpha() for ch in token) for token in remainder.split())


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

    # Case 2: Trailing civic token without comma (only if street has a non-DUG alpha word)
    match = _TRAILING_CIVICO_RE.match(cleaned_street)
    if match:
        candidate_street = match.group("street").strip().rstrip(",").strip()
        candidate_civico = match.group("civico").strip()
        if candidate_street and _has_non_dug_alpha_word(candidate_street):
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
    "CivicKey",
    "ParsedAddress",
    "SARDEGNA_PROV_SIGLE",
    "normalize_civico",
    "normalize_dug_prefix",
    "normalize_istat_code",
    "normalize_street",
    "normalize_text",
    "parse_address_and_civico",
    "street_body_tokens",
    "street_match_score",
    "token_overlap_score",
]
