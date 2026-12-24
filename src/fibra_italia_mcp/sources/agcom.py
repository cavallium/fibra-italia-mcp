"""AGCOM Broadband Map municipal CSV and Visura 20m civic-grid adapter."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
import re
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import httpx

from fibra_italia_mcp.cache import CachedDatasetLoader, DiskCache, TTLLRUCache
from fibra_italia_mcp.models import (
    AgcomMunicipalStats,
    CivicSourceResult,
    Coordinates,
    FtthStatus,
    MunicipalityRef,
    Technology,
)
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    SARDEGNA_PROVINCE_NAMES,
    CivicKey,
    bilingual_name_variants,
    canonicalize_wholesaler,
    decode_csv_bytes,
    generate_street_query_variants,
    normalize_civico,
    normalize_csv_headers,
    normalize_iso_date,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
    parse_italian_float,
    parse_italian_int,
    street_match_score,
)
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, fetch_bytes_limited

logger = logging.getLogger(__name__)

AGCOM_ARCGIS_SEARCH_URL: str = "https://geo.agcom.it/arcgis/sharing/rest/search"
AGCOM_ARCGIS_ITEM_DATA_URL: str = (
    "https://geo.agcom.it/arcgis/sharing/rest/content/items/{item_id}/data"
)
AGCOM_GEOCODE_BASE_URL: str = (
    "https://geo3.agcom.it/MapET-SFS/rest/services/Utilities/Geocode/GeocodeServer"
)
AGCOM_SUGGEST_URL: str = f"{AGCOM_GEOCODE_BASE_URL}/suggest"
AGCOM_FIND_CANDIDATES_URL: str = f"{AGCOM_GEOCODE_BASE_URL}/findAddressCandidates"
AGCOM_GRID20_QUERY_URL: str = (
    "https://geo.agcom.it/server/rest/services/grid20/"
    "BBmap_grid20_BB6_down_speed_20201207_dyn_prod/MapServer/0/query"
)

AGCOM_CSV_CACHE_KEY: str = "agcom_reportistica_comuni.csv"
AGCOM_META_CACHE_KEY: str = "agcom_reportistica_comuni_meta.json"
AGCOM_CSV_TTL_SECONDS: float = 24 * 3600.0
AGCOM_MAX_DISCOVERY_PAGES: int = 5
AGCOM_CIVIC_TIMEOUT: float = 12.0

_CSV_BUNDLE_PREFIX: bytes = b"#AGCOM_META:"

REPORTISTICA_TITLE_RE = re.compile(r"^Reportistica (\d{6}) Comuni$")
_SIGLA_PARENS_RE = re.compile(r"\(([A-Za-z]{2})\)")
_SIGLA_COMMA_RE = re.compile(r",\s*([A-Za-z]{2})(?=\s*(?:,|$))")
_SAFE_GRID_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LEADING_CAP_RE = re.compile(r"^\d{5}\s+")
_STANDALONE_CAP_RE = re.compile(r"^\d{5}$", re.ASCII)
_TRAILING_SIGLA_TOKEN_RE = re.compile(r"\s+([A-Za-z]{2})$")
_HTML_BREAK_RE = re.compile(r"<br\s*/?>.*$", re.IGNORECASE | re.DOTALL)

# All 107+ current & historic Italian province automotive sigle (excludes SN, SC, II, AB, etc.)
_ITALIAN_PROV_SIGLE: frozenset[str] = frozenset(
    {
        "AG",
        "AL",
        "AN",
        "AO",
        "AP",
        "AQ",
        "AR",
        "AT",
        "AV",
        "BA",
        "BG",
        "BI",
        "BL",
        "BN",
        "BO",
        "BR",
        "BS",
        "BT",
        "BZ",
        "CA",
        "CB",
        "CE",
        "CH",
        "CI",
        "CL",
        "CN",
        "CO",
        "CR",
        "CS",
        "CT",
        "CZ",
        "EN",
        "FC",
        "FE",
        "FG",
        "FI",
        "FM",
        "FO",
        "FR",
        "GE",
        "GO",
        "GR",
        "IM",
        "IS",
        "KR",
        "LC",
        "LE",
        "LI",
        "LO",
        "LT",
        "LU",
        "MB",
        "MC",
        "ME",
        "MI",
        "MN",
        "MO",
        "MS",
        "MT",
        "NA",
        "NO",
        "NU",
        "OG",
        "OR",
        "OT",
        "PA",
        "PC",
        "PD",
        "PE",
        "PG",
        "PI",
        "PN",
        "PO",
        "PR",
        "PS",
        "PT",
        "PU",
        "PV",
        "PZ",
        "RA",
        "RC",
        "RE",
        "RG",
        "RI",
        "RM",
        "RN",
        "RO",
        "SA",
        "SI",
        "SO",
        "SP",
        "SR",
        "SS",
        "SU",
        "SV",
        "TA",
        "TE",
        "TN",
        "TO",
        "TP",
        "TR",
        "TS",
        "TV",
        "UD",
        "VA",
        "VB",
        "VC",
        "VE",
        "VI",
        "VR",
        "VS",
        "VT",
        "VV",
    }
)


def _pack_agcom_csv_bundle(csv_bytes: bytes, meta: dict[str, Any]) -> bytes:
    header = _CSV_BUNDLE_PREFIX + json.dumps(meta, separators=(",", ":")).encode("utf-8") + b"\n"
    return header + csv_bytes


def _unpack_agcom_csv_bundle(data: bytes) -> tuple[dict[str, Any] | None, bytes]:
    if not data.startswith(_CSV_BUNDLE_PREFIX):
        return None, data
    nl = data.find(b"\n")
    if nl == -1:
        return None, data
    raw_meta = data[len(_CSV_BUNDLE_PREFIX) : nl]
    body = data[nl + 1 :]
    try:
        parsed = json.loads(raw_meta.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Corrupt AGCOM CSV metadata header; stripping header to parse CSV body")
        return {}, body
    if isinstance(parsed, dict):
        return parsed, body
    logger.warning(
        "Non-dict AGCOM CSV metadata header (%s); stripping header to parse CSV body",
        type(parsed).__name__,
    )
    return {}, body


_DASH_SENTINELS: frozenset[str] = frozenset(
    {"-", "--", "\u2014", "\u2013", "n/a", "na", "null", "none"}
)
_PLACE_SENTINELS: frozenset[str] = frozenset({"-", "--", "\u2014", "\u2013", "n/a", "na", "null"})
_ABSENT_TECH_VALUES: frozenset[str] = frozenset({"0", "0.0", "no", "assente", "na", "false"})
_WEB_MERCATOR_HALF_EXTENT: float = 20037508.34
_WEB_MERCATOR_WKIDS: frozenset[int] = frozenset({3857, 102100, 102113, 900913})


def _scalar_to_clean_str(value: Any) -> str | None:
    """Convert finite scalar (str, int, float) excluding bool/containers/NaN/inf to stripped str."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return str(value).strip()
    if isinstance(value, (str, int)):
        return str(value).strip()
    return None


def _clean_dash(value: Any) -> str | None:
    s = _scalar_to_clean_str(value)
    if not s or s.lower() in _DASH_SENTINELS:
        return None
    return s


def _clean_place_name(value: Any) -> str | None:
    """Clean a geographic place name without discarding real names like 'None' (001168, TO)."""
    s = _scalar_to_clean_str(value)
    if not s or s.lower() in _PLACE_SENTINELS:
        return None
    return s


def _clean_subregion_name(value: Any) -> str | None:
    """Clean a province/sigla name (preserving Napoli sigla 'NA' alongside 'None')."""
    s = _scalar_to_clean_str(value)
    if s == "NA":
        return "NA"
    return _clean_place_name(value)


def _clean_tech_best(value: Any) -> str | None:
    """Clean AGCOM ftth_best/fttc_best values, treating bool/na/false/zero/assente as absent."""
    cleaned = _clean_dash(value)
    if cleaned is None or cleaned.lower() in _ABSENT_TECH_VALUES:
        return None
    numeric = parse_italian_float(cleaned, allow_thousands_dot=True)
    if numeric is not None and numeric == 0.0:
        return None
    return cleaned


def _clean_grid_id(value: Any) -> str | None:
    cleaned = _clean_dash(value)
    if cleaned is None or not _SAFE_GRID_ID_RE.fullmatch(cleaned):
        return None
    return cleaned


def _first_clean(
    cleaner: Callable[[Any], str | None],
    *values: Any,
) -> str | None:
    """Return the first non-None cleaned value without short-circuiting on placeholders."""
    for value in values:
        cleaned = cleaner(value)
        if cleaned is not None:
            return cleaned
    return None


def _extract_wkid(sr: Any) -> int | None:
    """Extract a positive integer spatial reference WKID (preferring latestWkid over wkid)."""
    if not isinstance(sr, dict):
        return None
    for key in ("latestWkid", "wkid"):
        val = sr.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return None


def _web_mercator_to_wgs84(x: float, y: float) -> tuple[float, float] | None:
    """Convert EPSG:3857/102100 Web Mercator meters to WGS84 (lat, lon) degrees."""
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if abs(x) > _WEB_MERCATOR_HALF_EXTENT or abs(y) > _WEB_MERCATOR_HALF_EXTENT:
        return None
    lon = x * 180.0 / _WEB_MERCATOR_HALF_EXTENT
    lat = math.degrees(
        2.0 * math.atan(math.exp(y * math.pi / _WEB_MERCATOR_HALF_EXTENT)) - math.pi / 2.0
    )
    if not _is_valid_wgs84(lat, lon):
        return None
    return lat, lon


def _parse_optional_float(
    value: Any,
    *,
    allow_thousands_dot: bool = False,
) -> float | None:
    return parse_italian_float(value, allow_thousands_dot=allow_thousands_dot)


def _is_valid_wgs84(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    return not (lat == 0.0 and lon == 0.0)


def _aammgg_to_iso_date(aammgg: str) -> str:
    return f"20{aammgg[0:2]}-{aammgg[2:4]}-{aammgg[4:6]}"


def _names_match_bilingual(a: str, b: str) -> bool:
    return bool(bilingual_name_variants(a) & bilingual_name_variants(b))


def _parse_wholesalers(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in re.split(r"[;,]", raw):
        canon = canonicalize_wholesaler(part)
        if canon and canon not in seen:
            seen.add(canon)
            result.append(canon)
    return result


def _extract_sigla_from_text(text: str) -> str | None:
    parens = [p.upper() for p in _SIGLA_PARENS_RE.findall(text) if p.upper() in _ITALIAN_PROV_SIGLE]
    if parens:
        return parens[-1]
    comma_matches = [
        m.upper() for m in _SIGLA_COMMA_RE.findall(text) if m.upper() in _ITALIAN_PROV_SIGLE
    ]
    if comma_matches:
        return comma_matches[-1]
    return None


def _extract_comune_from_suggestion(text: str) -> str:
    first_part = text.split(",", 1)[0]
    cleaned = _SIGLA_PARENS_RE.sub("", first_part)
    return cleaned.strip()


def _sigla_matches_municipality(
    candidate_sigla: str | None,
    municipality: MunicipalityRef,
    *,
    allow_sardegna_fallback: bool,
) -> bool:
    if candidate_sigla is None:
        return False
    cand_up = candidate_sigla.upper()
    if cand_up == municipality.sigla_provincia.upper():
        return True
    return bool(
        allow_sardegna_fallback
        and normalize_text(municipality.regione) == "sardegna"
        and cand_up in SARDEGNA_PROV_SIGLE
    )


def _format_civic_query(civic_key: CivicKey) -> str:
    if civic_key.base_number == "SNC":
        return "SNC"
    parts = [civic_key.base_number]
    if civic_key.exponent:
        parts.append(f"/{civic_key.exponent}")
    base = "".join(parts)
    if civic_key.color:
        return f"{base} {civic_key.color}"
    return base


def _iter_valid_suggestions(suggestions: Any) -> Iterator[tuple[dict[str, Any], str]]:
    """Yield (suggestion_dict, stripped_text) pairs for valid dict suggestions with magicKey."""
    if not isinstance(suggestions, list):
        return
    for sug in suggestions:
        if not isinstance(sug, dict):
            continue
        text = str(sug.get("text", "")).strip()
        if text and sug.get("magicKey"):
            yield sug, text


def _stage1_exact_match(
    suggestions: Sequence[tuple[dict[str, Any], str]],
    target_names: set[str],
    target_provs: set[str],
    target_sigla: str,
) -> dict[str, Any] | None:
    for sug, text in suggestions:
        sug_comune_raw = _extract_comune_from_suggestion(text)
        if not (bilingual_name_variants(sug_comune_raw) & target_names):
            continue

        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla is not None:
            if sug_sigla == target_sigla:
                return sug
            # Explicitly reject conflicting non-None sigla even for provincial capitals
            continue

        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) > 1 and any(
            bool(bilingual_name_variants(part) & target_provs) for part in parts[1:]
        ):
            return sug
    return None


def _stage1_sardegna_match(
    suggestions: Sequence[tuple[dict[str, Any], str]],
    target_names: set[str],
) -> dict[str, Any] | None:
    matches = [
        sug
        for sug, text in suggestions
        if bool(bilingual_name_variants(_extract_comune_from_suggestion(text)) & target_names)
        and _extract_sigla_from_text(text) in SARDEGNA_PROV_SIGLE
    ]
    return matches[0] if len(matches) == 1 else None


def _stage1_unique_no_sigla_match(
    suggestions: Sequence[tuple[dict[str, Any], str]],
    target_names: set[str],
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for sug, text in suggestions:
        if _extract_sigla_from_text(text) is not None:
            continue
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) == 1 and bool(bilingual_name_variants(parts[0]) & target_names):
            matches.append(sug)
    return matches[0] if len(matches) == 1 else None


def _select_stage1_municipality(
    suggestions: list[Any],
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    valid = list(_iter_valid_suggestions(suggestions))
    target_names = bilingual_name_variants(municipality.comune)
    target_provs = bilingual_name_variants(municipality.provincia)
    target_sigla = municipality.sigla_provincia.upper()

    # Pass 1: exact normalized (or bilingual) comune + exact sigla or explicit provincia segment
    exact = _stage1_exact_match(valid, target_names, target_provs, target_sigla)
    if exact is not None:
        return exact

    # Pass 2: bounded Sardegna sigla-set fallback when regione == Sardegna
    if normalize_text(municipality.regione) == "sardegna":
        sardegna = _stage1_sardegna_match(valid, target_names)
        if sardegna is not None:
            return sardegna

    # Pass 3: unique suggestion with exact (or bilingual) comune and no sigla or conflicting parts
    return _stage1_unique_no_sigla_match(valid, target_names)


def _is_municipality_segment(segment: str, municipality: MunicipalityRef) -> bool:
    """Return True if a comma-separated segment represents municipality/province/region."""
    cleaned = _SIGLA_PARENS_RE.sub("", segment).strip()
    cleaned = _LEADING_CAP_RE.sub("", cleaned).strip()
    trailing_m = _TRAILING_SIGLA_TOKEN_RE.search(cleaned)
    if trailing_m and trailing_m.group(1).upper() in _ITALIAN_PROV_SIGLE:
        cleaned = cleaned[: trailing_m.start()].strip()
    if not cleaned:
        return True
    if len(cleaned) == 2 and cleaned.upper() in _ITALIAN_PROV_SIGLE:
        return True

    seg_variants = bilingual_name_variants(cleaned)
    muni_variants = (
        bilingual_name_variants(municipality.comune)
        | bilingual_name_variants(municipality.provincia)
        | bilingual_name_variants(municipality.regione)
    )
    if normalize_text(municipality.regione) == "sardegna":
        muni_variants |= SARDEGNA_PROVINCE_NAMES
    return bool(seg_variants & muni_variants)


def _filter_stage2_segments(
    text: str,
    municipality: MunicipalityRef,
    *,
    fallback: str,
) -> str:
    parts = [p.strip() for p in text.split(",") if p.strip()]
    kept: list[str] = []
    for part in parts:
        part_clean = _SIGLA_PARENS_RE.sub("", part).strip()
        if not part_clean:
            continue
        if _is_municipality_segment(part, municipality):
            continue
        kept.append(part_clean)
    while len(kept) >= 2 and _STANDALONE_CAP_RE.fullmatch(kept[-1]):
        kept.pop()
    return " ".join(kept) if kept else fallback


def _extract_street_from_stage2(
    text: str,
    stage1_text: str,
    municipality: MunicipalityRef,
) -> str:
    stripped = text.strip()
    s1_clean = stage1_text.strip().rstrip(" ,;-")
    if (
        s1_clean
        and stripped.lower().startswith(s1_clean.lower())
        and len(stripped) > len(s1_clean)
        and stripped[len(s1_clean)] in " ,;-"
    ):
        remainder = stripped[len(s1_clean) :].strip(" ,;-")
        if remainder:
            if "," not in remainder:
                return remainder
            return _filter_stage2_segments(remainder, municipality, fallback=remainder)

    return _filter_stage2_segments(stripped, municipality, fallback=stripped)


def _select_stage2_street(
    suggestions: list[Any],
    street: str,
    stage1_text: str,
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    target_norm = normalize_street(street)
    best_sug: dict[str, Any] | None = None
    best_key: tuple[int, float] = (0, 0.0)

    for sug, text in _iter_valid_suggestions(suggestions):
        # Guard against cross-municipality drift if sigla is present
        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla is not None and not _sigla_matches_municipality(
            sug_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            continue

        cand_street = _extract_street_from_stage2(text, stage1_text, municipality)
        cand_norm = normalize_street(cand_street)
        exact = 1 if cand_norm == target_norm else 0
        score = street_match_score(street, cand_street)
        if score < 0.75 and not exact:
            continue
        rank = (exact, score)
        if rank > best_key:
            best_key = rank
            best_sug = sug

    return best_sug


def _try_normalize_civico(raw: str) -> CivicKey | None:
    try:
        return normalize_civico(raw)
    except ValueError:
        return None


def _strip_html_suffix(text: str) -> str:
    """Strip ArcGIS HTML '<br>...' metadata suffix from AGCOM Match_addr/address strings."""
    return _HTML_BREAK_RE.sub("", text).strip()


def _extract_street_and_civic_from_text(
    text: str,
    municipality: MunicipalityRef,
) -> tuple[str, CivicKey | None]:
    """Extract (street, civic_key) from a comma-separated AGCOM address/suggestion string."""
    cleaned_text = _strip_html_suffix(text)
    parts = [p.strip() for p in cleaned_text.split(",") if p.strip()]
    if not parts:
        return "", None

    # Drop leading/trailing municipality/province/region segments
    non_muni = [p for p in parts if not _is_municipality_segment(p, municipality)]
    if not non_muni:
        non_muni = parts

    # Drop standalone 5-digit Italian CAP trailing after street + civic
    # (e.g., "Milano, VIA TORINO, 2, 20123, MI" -> ["VIA TORINO", "2"],
    #  and "VIA TORINO 2, 20123, Milano, MI" -> ["VIA TORINO 2"])
    while len(non_muni) >= 2 and _STANDALONE_CAP_RE.fullmatch(non_muni[-1]):
        if len(non_muni) >= 3 or parse_address_and_civico(non_muni[0]).civic_key is not None:
            non_muni.pop()
        else:
            break

    joined = ", ".join(non_muni)
    parsed = parse_address_and_civico(joined)
    return parsed.street, parsed.civic_key


def _match_delimiter_bounded_prefix(text: str, prefix: str) -> str | None:
    """Return stripped remainder if text starts with prefix followed by a delimiter."""
    clean_prefix = prefix.strip().rstrip(" ,;-")
    if not clean_prefix:
        return None
    if len(text) <= len(clean_prefix):
        return None
    if not text.lower().startswith(clean_prefix.lower()):
        return None
    if text[len(clean_prefix)] not in " ,;-":
        return None
    remainder = text[len(clean_prefix) :].lstrip(" ,;-").strip()
    return remainder or None


def _select_stage3_civic(
    suggestions: list[Any],
    civic_key: CivicKey,
    stage2_text: str,
    expected_street: str,
    municipality: MunicipalityRef,
    *,
    alt_stage2_text: str | None = None,
) -> dict[str, Any] | None:
    prefixes = [stage2_text]
    if alt_stage2_text and alt_stage2_text != stage2_text:
        prefixes.append(alt_stage2_text)

    for sug, text in _iter_valid_suggestions(suggestions):
        # Guard against cross-municipality drift if sigla is present
        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla is not None and not _sigla_matches_municipality(
            sug_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            continue

        # 1. Delimiter-bounded prefix match against Stage 2 street suggestion
        for prefix in prefixes:
            remainder = _match_delimiter_bounded_prefix(text, prefix)
            if remainder is not None:
                cand_key = _try_normalize_civico(remainder)
                if cand_key is not None and cand_key == civic_key:
                    return sug

        # 2. Fallback: parse both street and civic and verify BOTH match
        cand_street, cand_key = _extract_street_and_civic_from_text(text, municipality)
        if (
            cand_key is not None
            and cand_key == civic_key
            and cand_street
            and street_match_score(expected_street, cand_street) >= 0.75
        ):
            return sug

    return None


def _address_contains_municipality_segment(
    address_str: str,
    municipality: MunicipalityRef,
) -> bool:
    """Verify municipality match via comma segments or whole-token match (never raw substring)."""
    target_variants = bilingual_name_variants(municipality.comune)
    if "," in address_str:
        for seg in address_str.split(","):
            cleaned = _SIGLA_PARENS_RE.sub("", seg).strip()
            cleaned = _LEADING_CAP_RE.sub("", cleaned).strip()
            trailing_m = _TRAILING_SIGLA_TOKEN_RE.search(cleaned)
            if trailing_m and trailing_m.group(1).upper() in _ITALIAN_PROV_SIGLE:
                cleaned = cleaned[: trailing_m.start()].strip()
            if bilingual_name_variants(cleaned) & target_variants:
                return True
        return False

    norm_addr = normalize_text(address_str)
    return any(
        re.search(rf"(?<!\w){re.escape(variant)}(?!\w)", norm_addr) for variant in target_variants
    )


def _clean_address_str(value: Any) -> str | None:
    raw = _clean_place_name(value)
    if raw is None:
        return None
    stripped = _strip_html_suffix(raw)
    return _clean_place_name(stripped)


def _first_attr_clean(
    attrs: dict[str, Any],
    keys: tuple[str, ...],
    *,
    cleaner: Callable[[Any], str | None] = _clean_place_name,
) -> str | None:
    for key in keys:
        cleaned = cleaner(attrs.get(key))
        if cleaned is not None:
            return cleaned
    return None


def _subregion_matches_municipality(
    subregion_clean: str,
    municipality: MunicipalityRef,
) -> bool:
    if len(subregion_clean) == 2 and subregion_clean.isalpha():
        return _sigla_matches_municipality(
            subregion_clean,
            municipality,
            allow_sardegna_fallback=True,
        )
    sub_variants = bilingual_name_variants(subregion_clean)
    prov_variants = bilingual_name_variants(municipality.provincia)
    if sub_variants & prov_variants:
        return True
    return normalize_text(municipality.regione) == "sardegna" and bool(
        sub_variants & SARDEGNA_PROVINCE_NAMES
    )


def _candidate_matches_municipality(
    candidate: dict[str, Any],
    municipality: MunicipalityRef,
) -> bool:
    raw_attrs = candidate.get("attributes")
    attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}

    # Check explicit city attribute if provided (supports bilingual e.g. Bolzano/Bozen)
    city_attr_clean = _first_attr_clean(attrs, ("City", "Comune", "COMUNE", "comune", "PlaceName"))
    if city_attr_clean is not None and not _names_match_bilingual(
        city_attr_clean, municipality.comune
    ):
        return False

    # Check province/sigla attribute if provided
    subregion_clean = _first_attr_clean(
        attrs,
        ("Subregion", "Provincia", "PROVINCIA", "Sigla"),
        cleaner=_clean_subregion_name,
    )
    if subregion_clean is not None and not _subregion_matches_municipality(
        subregion_clean, municipality
    ):
        return False

    # Cross-check address string if present (strip ArcGIS '<br>...' HTML metadata suffix)
    address_str = (
        _first_clean(_clean_address_str, candidate.get("address"), attrs.get("Match_addr")) or ""
    )
    if address_str:
        addr_sigla = _extract_sigla_from_text(address_str)
        if addr_sigla is not None and not _sigla_matches_municipality(
            addr_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            return False
        if not city_attr_clean and not _address_contains_municipality_segment(
            address_str, municipality
        ):
            return False

    return True


def _candidate_matches_street_and_civic(
    candidate: dict[str, Any],
    expected_street: str,
    stage2_street: str,
    civic_key: CivicKey,
    municipality: MunicipalityRef,
) -> bool:
    """Verify Stage 4 candidate has BOTH a matching street AND an exact civic number."""
    raw_attrs = candidate.get("attributes")
    attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
    address_str = (
        _first_clean(_clean_address_str, candidate.get("address"), attrs.get("Match_addr")) or ""
    )

    cand_street = ""
    cand_civic: CivicKey | None = None

    if address_str:
        cand_street, cand_civic = _extract_street_and_civic_from_text(address_str, municipality)

    if not cand_street:
        raw_st = _first_clean(
            _clean_place_name,
            attrs.get("StAddr"),
            attrs.get("StName"),
            attrs.get("StreetName"),
            attrs.get("Street"),
            attrs.get("Thoroughfare"),
        )
        if raw_st is not None:
            pre_type = (
                _first_clean(_clean_place_name, attrs.get("StPreType"), attrs.get("DUG")) or ""
            )
            cand_street = f"{pre_type} {raw_st}".strip()

    if cand_civic is None:
        raw_num = _first_clean(
            _clean_dash,
            attrs.get("AddNum"),
            attrs.get("HouseNumber"),
            attrs.get("Civico"),
        )
        if raw_num is not None:
            cand_civic = _try_normalize_civico(raw_num)

    if not cand_street or cand_civic is None:
        return False

    score = max(
        street_match_score(expected_street, cand_street),
        street_match_score(stage2_street, cand_street),
    )
    if score < 0.75:
        return False

    return cand_civic == civic_key


_AGCOM_REQUIRED_COLUMNS: frozenset[str] = frozenset({"pro com", "copertura ftth desi"})


def _raise_if_arcgis_error(payload: Any, context: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError(f"Unexpected non-object JSON from AGCOM {context}")
    err = payload.get("error")
    if err:
        if isinstance(err, dict):
            code = err.get("code")
            message = err.get("message") or str(err)
            raise RuntimeError(f"ArcGIS error in {context} (code={code}): {message}")
        raise RuntimeError(f"ArcGIS error in {context}: {err}")
    return payload


def _resolve_header_alias(
    norm_to_raw: dict[str, str],
    aliases: tuple[str, ...],
    fallback_predicate: Callable[[str], bool],
) -> str | None:
    for alias in aliases:
        if alias in norm_to_raw:
            return norm_to_raw[alias]
    for norm_k, raw_k in norm_to_raw.items():
        if fallback_predicate(norm_k):
            return raw_k
    return None


def _map_agcom_csv_headers(fieldnames: Sequence[str]) -> dict[str, str]:
    """Pre-compute logical column -> raw CSV header mapping once per CSV file."""
    norm_to_raw = normalize_csv_headers(fieldnames)

    missing = sorted(_AGCOM_REQUIRED_COLUMNS - set(norm_to_raw))
    if missing:
        raise ValueError(f"AGCOM municipal CSV missing required columns: {missing}")

    direct_keys = {
        "pro_com": "pro com",
        "ftth_coverage_desi_pct": "copertura ftth desi",
        "ftth_coverage_20m_pct": "copertura ftth 20m",
        "desi_confidence": "confidenza desi",
        "resident_households": "famiglie residenti calcolato",
        "ftth_households": "famiglie raggiunte ftth calcolato",
        "grid_20m_cells": "celle 20m x 20m raggiunte",
        "ftth_grid_20m_cells": "celle 20m x 20m raggiunte ftth",
        "ftth_households_20m": "famiglie raggiunte ftth 20 m calcolato",
        "fttc_grid_20m_cells": "celle 20m x 20m raggiunte fttc",
    }
    col_map = {
        logical: norm_to_raw[norm_key]
        for logical, norm_key in direct_keys.items()
        if norm_key in norm_to_raw
    }

    # Postal address columns: support both short headers and live '(se fornito/disponibile)' forms
    postal_col = _resolve_header_alias(
        norm_to_raw,
        (
            "indirizzi postali distinti",
            "indirizzi postali distinti se fornito disponibile",
            "indirizzi postali distinti se forniti disponibili",
        ),
        lambda k: k.startswith("indirizzi postali distinti") and "ftth" not in k,
    )
    if postal_col is not None:
        col_map["postal_addresses"] = postal_col

    ftth_postal_col = _resolve_header_alias(
        norm_to_raw,
        (
            "indirizzi postali distinti ftth",
            "indirizzi postali distinti se forniti disponibili ftth",
            "indirizzi postali distinti se fornito disponibile ftth",
            "indirizzi postali distinti ftth se forniti disponibili",
            "indirizzi postali distinti ftth se fornito disponibile",
        ),
        lambda k: k.startswith("indirizzi postali distinti") and "ftth" in k,
    )
    if ftth_postal_col is not None:
        col_map["ftth_postal_addresses"] = ftth_postal_col

    return col_map


def _parse_agcom_municipal_csv(data: bytes) -> dict[str, dict[str, Any]]:
    text = decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if not reader.fieldnames:
        raise ValueError("AGCOM municipal CSV contains no header row")

    col_map = _map_agcom_csv_headers(reader.fieldnames)
    pro_com_col = col_map["pro_com"]
    desi_col = col_map["ftth_coverage_desi_pct"]
    cov20_col = col_map.get("ftth_coverage_20m_pct")
    conf_col = col_map.get("desi_confidence")
    res_hh_col = col_map.get("resident_households")
    ftth_hh_col = col_map.get("ftth_households")
    postal_col = col_map.get("postal_addresses")
    ftth_postal_col = col_map.get("ftth_postal_addresses")
    grid_col = col_map.get("grid_20m_cells")
    ftth_grid_col = col_map.get("ftth_grid_20m_cells")
    ftth_hh20_col = col_map.get("ftth_households_20m")
    fttc_grid_col = col_map.get("fttc_grid_20m_cells")

    rows_by_istat: dict[str, dict[str, Any]] = {}
    for raw_row in reader:
        pro_com_raw = (raw_row.get(pro_com_col) or "").strip()
        if not pro_com_raw:
            continue
        try:
            codice_istat = normalize_istat_code(pro_com_raw)
        except ValueError:
            continue

        rows_by_istat[codice_istat] = {
            "ftth_coverage_desi_pct": parse_italian_float(
                raw_row.get(desi_col), allow_thousands_dot=True
            ),
            "ftth_coverage_20m_pct": (
                parse_italian_float(raw_row.get(cov20_col), allow_thousands_dot=True)
                if cov20_col
                else None
            ),
            "desi_confidence": _clean_dash(raw_row.get(conf_col)) if conf_col else None,
            "resident_households": (
                parse_italian_int(raw_row.get(res_hh_col)) if res_hh_col else None
            ),
            "ftth_households": (
                parse_italian_int(raw_row.get(ftth_hh_col)) if ftth_hh_col else None
            ),
            "postal_addresses": (
                parse_italian_int(raw_row.get(postal_col)) if postal_col else None
            ),
            "ftth_postal_addresses": (
                parse_italian_int(raw_row.get(ftth_postal_col)) if ftth_postal_col else None
            ),
            "grid_20m_cells": parse_italian_int(raw_row.get(grid_col)) if grid_col else None,
            "ftth_grid_20m_cells": (
                parse_italian_int(raw_row.get(ftth_grid_col)) if ftth_grid_col else None
            ),
            "details": {
                "ftth_households_20m": (
                    parse_italian_int(raw_row.get(ftth_hh20_col)) if ftth_hh20_col else None
                ),
                "fttc_grid_20m_cells": (
                    parse_italian_int(raw_row.get(fttc_grid_col)) if fttc_grid_col else None
                ),
            },
        }
    if not rows_by_istat:
        raise ValueError("AGCOM municipal CSV contains no valid municipality rows")
    return rows_by_istat


_AgcomMunicipalBundle = tuple[dict[str, dict[str, Any]], dict[str, Any]]


def _visura_error(message: str) -> CivicSourceResult:
    return CivicSourceResult(
        source="agcom_visura_20m",
        source_kind="institutional_grid_20m",
        status="error",
        ftth_status="unknown",
        best_technology="UNKNOWN",
        error=message,
    )


class AgcomClient:
    """Client for AGCOM municipal FTTH CSV and Visura 20m civic coverage."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        cache: DiskCache,
        civic_cache: TTLLRUCache[Any, CivicSourceResult] | None = None,
    ) -> None:
        self._client = client
        self._cache = cache
        self._civic_cache: TTLLRUCache[Any, CivicSourceResult] = (
            civic_cache if civic_cache is not None else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
        )
        self._municipal_loader: CachedDatasetLoader[_AgcomMunicipalBundle] = CachedDatasetLoader(
            cache=cache,
            key=AGCOM_CSV_CACHE_KEY,
            ttl_seconds=AGCOM_CSV_TTL_SECONDS,
            parser=self._parse_municipal_bundle,
        )

    async def _discover_latest_reportistica(self) -> tuple[str, str, str]:
        """Discover the latest Reportistica AAMMGG Comuni CSV item via paginated ArcGIS search."""
        best_aammgg = ""
        best_item_id = ""
        best_title = ""

        start = 1
        for _ in range(AGCOM_MAX_DISCOVERY_PAGES):
            raw = await fetch_bytes_limited(
                self._client,
                "GET",
                AGCOM_ARCGIS_SEARCH_URL,
                max_bytes=MAX_HTTP_BYTES,
                params={
                    "q": "title:Reportistica Comuni",
                    "num": "100",
                    "sortField": "modified",
                    "sortOrder": "desc",
                    "f": "json",
                    "start": str(start),
                },
            )
            payload = _raise_if_arcgis_error(
                json.loads(raw.decode("utf-8")),
                "ArcGIS search",
            )
            raw_results = payload.get("results")
            results = raw_results if isinstance(raw_results, list) else []
            for item in results:
                if not isinstance(item, dict) or item.get("type") != "CSV":
                    continue
                title = str(item.get("title") or "").strip()
                match = REPORTISTICA_TITLE_RE.fullmatch(title)
                if not match:
                    continue
                aammgg = match.group(1)
                item_id = str(item.get("id") or "").strip()
                if item_id and _SAFE_GRID_ID_RE.fullmatch(item_id) and aammgg > best_aammgg:
                    best_aammgg = aammgg
                    best_item_id = item_id
                    best_title = title

            next_start = payload.get("nextStart")
            if (
                not results
                or isinstance(next_start, bool)
                or not isinstance(next_start, int)
                or next_start <= start
            ):
                break
            start = next_start

        if not best_item_id:
            raise ValueError("No AGCOM 'Reportistica AAMMGG Comuni' CSV found in ArcGIS search")

        return best_item_id, best_title, _aammgg_to_iso_date(best_aammgg)

    async def _fetch_latest_municipal_csv(self) -> bytes:
        item_id, title, data_date = await self._discover_latest_reportistica()
        if not _SAFE_GRID_ID_RE.fullmatch(item_id):
            raise ValueError(f"Invalid AGCOM ArcGIS item_id: {item_id!r}")
        csv_bytes = await fetch_bytes_limited(
            self._client,
            "GET",
            AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id=item_id),
            max_bytes=MAX_HTTP_BYTES,
        )
        meta: dict[str, Any] = {
            "item_id": item_id,
            "title": title,
            "data_date": data_date,
        }
        return _pack_agcom_csv_bundle(csv_bytes, meta)

    def _read_cached_meta(self) -> dict[str, Any]:
        cached = self._cache.get(AGCOM_META_CACHE_KEY, AGCOM_CSV_TTL_SECONDS)
        if cached is None:
            return {}
        try:
            parsed = json.loads(cached[0].decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _parse_municipal_bundle(self, raw_blob: bytes) -> _AgcomMunicipalBundle:
        """Atomically unpack/parse CSV index and metadata (resolving legacy sidecar meta)."""
        bundled_meta, csv_bytes = _unpack_agcom_csv_bundle(raw_blob)
        parsed_index = _parse_agcom_municipal_csv(csv_bytes)
        meta = bundled_meta if bundled_meta is not None else self._read_cached_meta()
        return parsed_index, meta

    async def _load_municipal_bundle(self) -> tuple[_AgcomMunicipalBundle, list[str]]:
        bundle, is_stale, stale_age = await self._municipal_loader.load(
            self._fetch_latest_municipal_csv
        )
        caveats = (
            [f"AGCOM municipal dataset served from stale cache (age: {int(stale_age)}s)."]
            if is_stale
            else []
        )
        return bundle, caveats

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> AgcomMunicipalStats:
        """Return official AGCOM municipal FTTH coverage statistics."""
        try:
            (index, meta), caveats = await self._load_municipal_bundle()
        except Exception as exc:
            logger.warning("AGCOM municipal fetch failed (%s)", type(exc).__name__)
            return AgcomMunicipalStats(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        record = index.get(municipality.codice_istat)
        if record is None:
            caveats.append(
                f"Municipality '{municipality.comune}' ({municipality.codice_istat}) "
                "was not found in AGCOM municipal CSV."
            )
            return AgcomMunicipalStats(
                status="not_found",
                dataset_title=meta.get("title"),
                data_date=meta.get("data_date"),
                caveats=caveats,
            )

        return AgcomMunicipalStats(
            status="ok",
            ftth_coverage_desi_pct=record["ftth_coverage_desi_pct"],
            ftth_coverage_20m_pct=record["ftth_coverage_20m_pct"],
            desi_confidence=record["desi_confidence"],
            resident_households=record["resident_households"],
            ftth_households=record["ftth_households"],
            postal_addresses=record["postal_addresses"],
            ftth_postal_addresses=record["ftth_postal_addresses"],
            grid_20m_cells=record["grid_20m_cells"],
            ftth_grid_20m_cells=record["ftth_grid_20m_cells"],
            data_date=meta.get("data_date"),
            dataset_title=meta.get("title"),
            caveats=caveats,
            details=record["details"],
        )

    async def _post_geocode_json(self, url: str, form_data: dict[str, str]) -> dict[str, Any]:
        raw = await fetch_bytes_limited(
            self._client,
            "POST",
            url,
            max_bytes=MAX_HTTP_BYTES,
            data=form_data,
        )
        payload = json.loads(raw.decode("utf-8"))
        return _raise_if_arcgis_error(payload, "geocode service")

    @staticmethod
    def _visura_not_found(
        caveat: str,
        *,
        grid_20m_id: str | None = None,
    ) -> CivicSourceResult:
        return CivicSourceResult(
            source="agcom_visura_20m",
            source_kind="institutional_grid_20m",
            status="not_found",
            grid_20m_id=grid_20m_id,
            caveats=[caveat],
        )

    async def _resolve_stage1(
        self,
        municipality: MunicipalityRef,
    ) -> tuple[str, str] | CivicSourceResult:
        s1_payload = await self._post_geocode_json(
            AGCOM_SUGGEST_URL,
            {"text": municipality.comune, "maxSuggestions": "10", "f": "json"},
        )
        s1 = _select_stage1_municipality(s1_payload.get("suggestions") or [], municipality)
        if s1 is None:
            return self._visura_not_found("AGCOM Visura geocoder did not match municipality.")
        return str(s1["text"]).strip().rstrip(" ,"), str(s1["magicKey"])

    async def _resolve_stage2(
        self,
        municipality: MunicipalityRef,
        street: str,
        s1_text: str,
        s1_key: str,
    ) -> tuple[str, str, str] | CivicSourceResult:
        street_queries: list[str] = []
        seen_queries: set[str] = set()
        for q in (street.strip(), *generate_street_query_variants(street)):
            q_clean = q.strip()
            q_low = q_clean.lower()
            if q_clean and q_low not in seen_queries:
                seen_queries.add(q_low)
                street_queries.append(q_clean)

        s2: dict[str, Any] | None = None
        for street_query in street_queries:
            s2_payload = await self._post_geocode_json(
                AGCOM_SUGGEST_URL,
                {
                    "text": f"{s1_text}, {street_query}",
                    "magicKey": s1_key,
                    "maxSuggestions": "10",
                    "f": "json",
                },
            )
            s2 = _select_stage2_street(
                s2_payload.get("suggestions") or [],
                street,
                s1_text,
                municipality,
            )
            if s2 is not None:
                break

        if s2 is None:
            return self._visura_not_found(
                "AGCOM Visura geocoder did not match street inside municipality."
            )
        s2_text = str(s2["text"]).strip().rstrip(" ,")
        s2_key = str(s2["magicKey"])
        stage2_street = _extract_street_from_stage2(s2_text, s1_text, municipality)
        return s2_text, s2_key, stage2_street

    async def _resolve_stage3(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
        s2_text: str,
        s2_key: str,
        stage2_street: str,
    ) -> tuple[str, str] | CivicSourceResult:
        # Build optional pre-slash bilingual Stage 2 prefix (e.g. "Bolzano, VIA MUSEO")
        alt_s2_text: str | None = None
        if "," in s2_text:
            s2_muni_prefix, s2_rest = s2_text.split(",", 1)
            if "/" in s2_muni_prefix:
                pre_slash = s2_muni_prefix.split("/", 1)[0].strip()
                if pre_slash:
                    alt_s2_text = f"{pre_slash},{s2_rest}"

        civic_query = _format_civic_query(civic_key)
        civic_queries = [civic_query]
        if civic_key.base_number != civic_query:
            civic_queries.append(civic_key.base_number)

        s3_prefixes = [s2_text]
        if alt_s2_text is not None:
            s3_prefixes.append(alt_s2_text)

        s3: dict[str, Any] | None = None
        for prefix_text in s3_prefixes:
            for c_query in civic_queries:
                s3_payload = await self._post_geocode_json(
                    AGCOM_SUGGEST_URL,
                    {
                        "text": f"{prefix_text}, {c_query}",
                        "magicKey": s2_key,
                        "maxSuggestions": "10",
                        "f": "json",
                    },
                )
                s3 = _select_stage3_civic(
                    s3_payload.get("suggestions") or [],
                    civic_key,
                    s2_text,
                    stage2_street or street,
                    municipality,
                    alt_stage2_text=alt_s2_text,
                )
                if s3 is not None:
                    break
            if s3 is not None:
                break

        if s3 is None:
            return self._visura_not_found(
                "AGCOM Visura geocoder did not find an exact civic number match."
            )
        return str(s3["text"]).strip(), str(s3["magicKey"])

    async def _resolve_stage4(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
        s3_text: str,
        s3_key: str,
        stage2_street: str,
    ) -> tuple[dict[str, Any], int | None] | CivicSourceResult:
        cand_payload = await self._post_geocode_json(
            AGCOM_FIND_CANDIDATES_URL,
            {
                "SingleLine": s3_text,
                "magicKey": s3_key,
                "outFields": "*",
                "outSR": "4326",
                "f": "json",
            },
        )
        raw_candidates = cand_payload.get("candidates")
        candidates = raw_candidates if isinstance(raw_candidates, list) else []
        if not candidates:
            return self._visura_not_found(
                "AGCOM Visura findAddressCandidates returned no candidates."
            )

        payload_wkid = _extract_wkid(cand_payload.get("spatialReference"))
        saw_city_mismatch = False
        best_cand: dict[str, Any] | None = None
        best_score = float("-inf")
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            if not _candidate_matches_municipality(cand, municipality):
                saw_city_mismatch = True
                continue
            if not _candidate_matches_street_and_civic(
                cand,
                street,
                stage2_street or street,
                civic_key,
                municipality,
            ):
                continue
            raw_score = cand.get("score")
            cand_score = (
                float(raw_score)
                if isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                and math.isfinite(float(raw_score))
                else 0.0
            )
            if best_cand is None or cand_score > best_score:
                best_cand = cand
                best_score = cand_score

        if best_cand is not None:
            return best_cand, payload_wkid

        caveat = (
            "Rejected AGCOM Visura candidate due to cross-city municipality mismatch."
            if saw_city_mismatch
            else "Rejected AGCOM Visura candidate due to street or civic number mismatch."
        )
        return self._visura_not_found(caveat)

    async def _execute_grid20_query(self, params: dict[str, str]) -> list[dict[str, Any]]:
        grid_raw = await fetch_bytes_limited(
            self._client,
            "GET",
            AGCOM_GRID20_QUERY_URL,
            max_bytes=MAX_HTTP_BYTES,
            params=params,
        )
        grid_payload = _raise_if_arcgis_error(
            json.loads(grid_raw.decode("utf-8")),
            "grid20 query",
        )
        features = grid_payload.get("features") or []
        return [f for f in features if isinstance(f, dict)] if isinstance(features, list) else []

    @staticmethod
    def _build_point_grid20_params(
        loc_x: float,
        loc_y: float,
        *,
        wkid: int | None = None,
    ) -> dict[str, str]:
        if wkid is not None:
            in_sr = str(wkid)
        else:
            in_sr = "3857" if (abs(loc_x) > 180.0 or abs(loc_y) > 90.0) else "4326"
        return {
            "outFields": "*",
            "returnGeometry": "false",
            "f": "json",
            "geometry": json.dumps({"x": loc_x, "y": loc_y}),
            "geometryType": "esriGeometryPoint",
            "inSR": in_sr,
            "spatialRel": "esriSpatialRelIntersects",
        }

    async def _query_grid20(
        self,
        *,
        grid_id: str | None,
        loc_x: float | None,
        loc_y: float | None,
        loc_wkid: int | None = None,
    ) -> CivicSourceResult:
        has_valid_loc = (
            loc_x is not None and loc_y is not None and not (loc_x == 0.0 and loc_y == 0.0)
        )
        if grid_id is None and not has_valid_loc:
            return self._visura_not_found(
                "AGCOM Visura candidate lacked both 20m grid ID and coordinates."
            )

        features: list[dict[str, Any]] = []
        if grid_id is not None:
            features = await self._execute_grid20_query(
                {
                    "outFields": "*",
                    "returnGeometry": "false",
                    "f": "json",
                    "where": f"key_str_grid_20='{grid_id}'",
                }
            )

        # Retry once with spatial point query when grid_id is absent or returned no feature
        if not features and has_valid_loc and loc_x is not None and loc_y is not None:
            features = await self._execute_grid20_query(
                self._build_point_grid20_params(loc_x, loc_y, wkid=loc_wkid)
            )

        if not features:
            return self._visura_not_found(
                "AGCOM 20m grid query returned no feature for this address.",
                grid_20m_id=grid_id,
            )

        raw_attrs = features[0].get("attributes")
        attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
        return self._build_civic_result(
            attrs,
            fallback_grid_id=grid_id,
            loc_x=loc_x,
            loc_y=loc_y,
            loc_wkid=loc_wkid,
        )

    async def _check_address_uncached(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> CivicSourceResult:
        s1_res = await self._resolve_stage1(municipality)
        if isinstance(s1_res, CivicSourceResult):
            return s1_res
        s1_text, s1_key = s1_res

        s2_res = await self._resolve_stage2(municipality, street, s1_text, s1_key)
        if isinstance(s2_res, CivicSourceResult):
            return s2_res
        s2_text, s2_key, stage2_street = s2_res

        s3_res = await self._resolve_stage3(
            municipality, street, civic_key, s2_text, s2_key, stage2_street
        )
        if isinstance(s3_res, CivicSourceResult):
            return s3_res
        s3_text, s3_key = s3_res

        cand_out = await self._resolve_stage4(
            municipality, street, civic_key, s3_text, s3_key, stage2_street
        )
        if isinstance(cand_out, CivicSourceResult):
            return cand_out
        cand_res, payload_wkid = cand_out

        raw_cand_attrs = cand_res.get("attributes")
        cand_attrs: dict[str, Any] = raw_cand_attrs if isinstance(raw_cand_attrs, dict) else {}
        agcom_ids = cand_attrs.get("AgcomIds")
        nested_grid_id = agcom_ids.get("gridid_20m") if isinstance(agcom_ids, dict) else None
        grid_id = _first_clean(
            _clean_grid_id,
            nested_grid_id,
            cand_attrs.get("Identificativo cella 20 metri"),
            cand_attrs.get("key_str_grid_20"),
        )

        raw_location = cand_res.get("location")
        location: dict[str, Any] = raw_location if isinstance(raw_location, dict) else {}
        loc_x = _parse_optional_float(location.get("x"))
        loc_y = _parse_optional_float(location.get("y"))
        loc_wkid = _extract_wkid(location.get("spatialReference")) or payload_wkid
        return await self._query_grid20(
            grid_id=grid_id,
            loc_x=loc_x,
            loc_y=loc_y,
            loc_wkid=loc_wkid,
        )

    @staticmethod
    def _resolve_coordinates(
        attrs: dict[str, Any],
        *,
        loc_x: float | None,
        loc_y: float | None,
        loc_wkid: int | None,
    ) -> Coordinates | None:
        lat = _parse_optional_float(attrs.get("lat"))
        lon = _parse_optional_float(attrs.get("lon"))
        if _is_valid_wgs84(lat, lon) and lat is not None and lon is not None:
            return Coordinates(lat=lat, lon=lon)
        if loc_x is None or loc_y is None:
            return None
        if loc_wkid in _WEB_MERCATOR_WKIDS:
            converted = _web_mercator_to_wgs84(loc_x, loc_y)
            return Coordinates(lat=converted[0], lon=converted[1]) if converted else None
        if (loc_wkid is None or loc_wkid == 4326) and _is_valid_wgs84(loc_y, loc_x):
            return Coordinates(lat=loc_y, lon=loc_x)
        if loc_wkid is None and (abs(loc_x) > 180.0 or abs(loc_y) > 90.0):
            converted = _web_mercator_to_wgs84(loc_x, loc_y)
            return Coordinates(lat=converted[0], lon=converted[1]) if converted else None
        return None

    def _build_civic_result(
        self,
        attrs: dict[str, Any],
        *,
        fallback_grid_id: str | None,
        loc_x: float | None,
        loc_y: float | None,
        loc_wkid: int | None = None,
    ) -> CivicSourceResult:
        ftth_best = _clean_tech_best(attrs.get("ftth_best"))
        fttc_best = _clean_tech_best(attrs.get("fttc_best"))
        ftth_wholesalers = _parse_wholesalers(_clean_dash(attrs.get("infrastruttura_ftthb_all")))
        vdsl_wholesalers = _parse_wholesalers(_clean_dash(attrs.get("infrastruttura_vdsl_all")))
        fwa_count = parse_italian_int(attrs.get("n_infrastrutture_totali_fwa")) or 0
        mobile_4g_count = parse_italian_int(attrs.get("n_infrastrutture_totali_4g"))
        mobile_5g_count = parse_italian_int(attrs.get("n_infrastrutture_totali_5g"))
        mobile_5gdss_count = parse_italian_int(attrs.get("n_infrastrutture_totali_5gdss"))
        speed_down_exp = _parse_optional_float(
            attrs.get("speed_down_exp"),
            allow_thousands_dot=True,
        )
        if speed_down_exp is not None and speed_down_exp <= 0.0:
            speed_down_exp = None
        speed_down_exp_text = _clean_dash(attrs.get("speed_down_exp_text"))

        secondary_non_ftth_tech: str | None
        if fttc_best is not None:
            secondary_non_ftth_tech = "FTTC"
        elif fwa_count > 0:
            secondary_non_ftth_tech = "FWA"
        else:
            secondary_non_ftth_tech = None

        caveats: list[str] = []
        ftth_status: FtthStatus
        best_technology: Technology
        active_wholesalers: list[str]
        max_download_mbps: float | None

        if ftth_best is not None or ftth_wholesalers:
            ftth_status = "available"
            best_technology = "FTTH"
            active_wholesalers = ftth_wholesalers
            max_download_mbps = speed_down_exp
            if (
                speed_down_exp is not None
                and speed_down_exp == 1000.0
                and speed_down_exp_text is not None
                and "10 giga" in speed_down_exp_text.lower()
            ):
                caveats.append(
                    "AGCOM numeric speed_down_exp is capped at 1000 Mbps for the "
                    f"'{speed_down_exp_text}' band."
                )
        elif fttc_best is not None:
            ftth_status = "unavailable"
            best_technology = "FTTC"
            active_wholesalers = []
            max_download_mbps = speed_down_exp
        elif fwa_count > 0:
            ftth_status = "unavailable"
            best_technology = "FWA"
            active_wholesalers = []
            max_download_mbps = speed_down_exp
        else:
            ftth_status = "unavailable"
            best_technology = "NONE"
            active_wholesalers = []
            max_download_mbps = None

        coordinates = self._resolve_coordinates(
            attrs,
            loc_x=loc_x,
            loc_y=loc_y,
            loc_wkid=loc_wkid,
        )

        grid_20m_id = _first_clean(_clean_grid_id, attrs.get("key_str_grid_20"), fallback_grid_id)
        data_date = normalize_iso_date(
            _clean_dash(attrs.get("wired_data")),
            prefer_day_first=True,
        )

        return CivicSourceResult(
            source="agcom_visura_20m",
            source_kind="institutional_grid_20m",
            status="ok",
            ftth_status=ftth_status,
            best_technology=best_technology,
            wholesalers=active_wholesalers,
            max_download_mbps=max_download_mbps,
            max_upload_mbps=None,
            grid_20m_id=grid_20m_id,
            coordinates=coordinates,
            data_date=data_date,
            caveats=caveats,
            details={
                "secondary_non_ftth_tech": secondary_non_ftth_tech,
                "fttc_best": fttc_best,
                "ftth_best": ftth_best,
                "fwa_count": fwa_count,
                "mobile_4g_count": mobile_4g_count,
                "mobile_5g_count": mobile_5g_count,
                "mobile_5gdss_count": mobile_5gdss_count,
                "speed_down_exp_text": speed_down_exp_text,
                "tipologia": _clean_dash(attrs.get("tipologia")),
                "vdsl_wholesalers": vdsl_wholesalers,
            },
        )

    async def check_address(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> CivicSourceResult:
        """Query AGCOM Visura 20m coverage for a normalized address and exact CivicKey."""
        cache_key = (
            "agcom",
            municipality.codice_istat,
            normalize_street(street),
            civic_key,
        )
        cached = self._civic_cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            result = await asyncio.wait_for(
                self._check_address_uncached(municipality, street, civic_key),
                timeout=AGCOM_CIVIC_TIMEOUT,
            )
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning("AGCOM Visura lookup timed out after %.1fs", AGCOM_CIVIC_TIMEOUT)
            return _visura_error(f"AGCOM Visura lookup timed out after {AGCOM_CIVIC_TIMEOUT:.1f}s")
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            logger.warning("AGCOM Visura HTTP error %d", status_code)
            return _visura_error(f"AGCOM Visura HTTP error {status_code}")
        except httpx.TimeoutException as exc:
            logger.warning("AGCOM Visura request timed out (%s)", type(exc).__name__)
            return _visura_error(f"AGCOM Visura request timed out ({type(exc).__name__})")
        except Exception as exc:
            logger.warning("AGCOM Visura lookup failed (%s)", type(exc).__name__)
            return _visura_error(f"AGCOM Visura lookup failed: {type(exc).__name__}: {exc}")

        self._civic_cache.set_if_cacheable(cache_key, result)
        return result


__all__ = [
    "AGCOM_ARCGIS_ITEM_DATA_URL",
    "AGCOM_ARCGIS_SEARCH_URL",
    "AGCOM_CIVIC_TIMEOUT",
    "AGCOM_CSV_CACHE_KEY",
    "AGCOM_CSV_TTL_SECONDS",
    "AGCOM_FIND_CANDIDATES_URL",
    "AGCOM_GEOCODE_BASE_URL",
    "AGCOM_GRID20_QUERY_URL",
    "AGCOM_MAX_DISCOVERY_PAGES",
    "AGCOM_META_CACHE_KEY",
    "AGCOM_SUGGEST_URL",
    "REPORTISTICA_TITLE_RE",
    "AgcomClient",
]
