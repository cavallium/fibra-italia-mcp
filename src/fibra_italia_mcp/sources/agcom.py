"""AGCOM Broadband Map municipal CSV and Visura 20m civic-grid adapter."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import math
import re
import time
from collections.abc import Sequence
from typing import Any

import httpx

from fibra_italia_mcp.cache import DiskCache, TTLLRUCache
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
    CivicKey,
    generate_street_query_variants,
    normalize_civico,
    normalize_iso_date,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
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
_THOUSANDS_DOT_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+$")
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

_SARDEGNA_PROVINCE_NAMES: frozenset[str] = frozenset(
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


def _decode_csv_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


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
    try:
        parsed = json.loads(raw_meta.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed, data[nl + 1 :]
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    return None, data


def _clean_dash(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s or s in {"-", "--", "N/A", "n/a", "null", "None"}:
        return None
    return s


def _parse_italian_pct(value: Any) -> float | None:
    s = _clean_dash(value)
    if s is None:
        return None
    cleaned = s.replace("%", "").strip()
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _parse_italian_int(value: Any) -> int | None:
    s = _clean_dash(value)
    if s is None:
        return None
    cleaned = s.replace(" ", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif _THOUSANDS_DOT_RE.fullmatch(cleaned):
        cleaned = cleaned.replace(".", "")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return round(val)


def _parse_optional_float(
    value: Any,
    *,
    allow_thousands_dot: bool = False,
) -> float | None:
    s = _clean_dash(value)
    if s is None:
        return None
    cleaned = s.replace(" ", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif allow_thousands_dot and _THOUSANDS_DOT_RE.fullmatch(cleaned):
        cleaned = cleaned.replace(".", "")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _is_valid_wgs84(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    return not (lat == 0.0 and lon == 0.0)


def _aammgg_to_iso_date(aammgg: str) -> str:
    return f"20{aammgg[0:2]}-{aammgg[2:4]}-{aammgg[4:6]}"


def _name_variants(name: str) -> set[str]:
    """Return normalized full name plus any bilingual '/'-split segments."""
    variants: set[str] = set()
    full = normalize_text(name)
    if full:
        variants.add(full)
    if "/" in name:
        for part in name.split("/"):
            part_norm = normalize_text(part)
            if part_norm:
                variants.add(part_norm)
    return variants


def _names_match_bilingual(a: str, b: str) -> bool:
    return bool(_name_variants(a) & _name_variants(b))


def _canonicalize_wholesaler(raw: str) -> str | None:
    cleaned = _clean_dash(raw)
    if cleaned is None:
        return None
    low = cleaned.lower()
    if "fibercop" in low:
        return "FiberCop"
    if "open fiber" in low or "openfiber" in low:
        return "Open Fiber"
    if "fastweb" in low:
        return "Fastweb"
    return cleaned


def _parse_wholesalers(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in re.split(r"[;,]", raw):
        canon = _canonicalize_wholesaler(part)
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


def _select_stage1_municipality(
    suggestions: list[dict[str, Any]],
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    target_names = _name_variants(municipality.comune)
    target_provs = _name_variants(municipality.provincia)
    target_sigla = municipality.sigla_provincia.upper()

    # Pass 1: exact normalized (or bilingual) comune + exact sigla or explicit provincia segment
    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue
        sug_comune_raw = _extract_comune_from_suggestion(text)
        if not (_name_variants(sug_comune_raw) & target_names):
            continue

        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla is not None:
            if sug_sigla == target_sigla:
                return sug
            # Explicitly reject conflicting non-None sigla even for provincial capitals
            continue

        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) > 1 and any(bool(_name_variants(part) & target_provs) for part in parts[1:]):
            return sug

    # Pass 2: bounded Sardegna sigla-set fallback when regione == Sardegna
    if normalize_text(municipality.regione) == "sardegna":
        sardegna_matches: list[dict[str, Any]] = []
        for sug in suggestions:
            text = str(sug.get("text", "")).strip()
            if not text or not sug.get("magicKey"):
                continue
            sug_comune_raw = _extract_comune_from_suggestion(text)
            sug_sigla = _extract_sigla_from_text(text)
            if (
                bool(_name_variants(sug_comune_raw) & target_names)
                and sug_sigla in SARDEGNA_PROV_SIGLE
            ):
                sardegna_matches.append(sug)
        if len(sardegna_matches) == 1:
            return sardegna_matches[0]

    # Pass 3: unique suggestion with exact (or bilingual) comune and no sigla or conflicting parts
    no_sigla_matches: list[dict[str, Any]] = []
    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue
        if _extract_sigla_from_text(text) is not None:
            continue
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) == 1 and bool(_name_variants(parts[0]) & target_names):
            no_sigla_matches.append(sug)
    if len(no_sigla_matches) == 1:
        return no_sigla_matches[0]

    return None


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

    seg_variants = _name_variants(cleaned)
    comune_variants = _name_variants(municipality.comune)
    regione_variants = _name_variants(municipality.regione)
    return bool(seg_variants & (comune_variants | regione_variants))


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
            return remainder

    parts = [p.strip() for p in stripped.split(",") if p.strip()]
    kept: list[str] = []
    for part in parts:
        part_clean = _SIGLA_PARENS_RE.sub("", part).strip()
        if not part_clean:
            continue
        if _is_municipality_segment(part, municipality):
            continue
        kept.append(part_clean)
    return " ".join(kept) if kept else stripped


def _select_stage2_street(
    suggestions: list[dict[str, Any]],
    street: str,
    stage1_text: str,
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    target_norm = normalize_street(street)
    best_sug: dict[str, Any] | None = None
    best_key: tuple[int, float] = (0, 0.0)

    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue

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
    # (e.g., "Milano, VIA TORINO, 2, 20123, MI" -> ["VIA TORINO", "2"])
    while len(non_muni) >= 3 and _STANDALONE_CAP_RE.fullmatch(non_muni[-1]):
        non_muni.pop()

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
    suggestions: list[dict[str, Any]],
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

    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue

        # Guard against cross-municipality drift if sigla is present
        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla is not None and not _sigla_matches_municipality(
            sug_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            continue

        # 1. Delimiter-bounded prefix match against Stage 2 street suggestion
        matched_via_prefix = False
        for prefix in prefixes:
            remainder = _match_delimiter_bounded_prefix(text, prefix)
            if remainder is not None:
                cand_key = _try_normalize_civico(remainder)
                if cand_key is not None and cand_key == civic_key:
                    return sug
                matched_via_prefix = True
        if matched_via_prefix:
            continue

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
    target_variants = _name_variants(municipality.comune)
    if "," in address_str:
        for seg in address_str.split(","):
            cleaned = _SIGLA_PARENS_RE.sub("", seg).strip()
            cleaned = _LEADING_CAP_RE.sub("", cleaned).strip()
            trailing_m = _TRAILING_SIGLA_TOKEN_RE.search(cleaned)
            if trailing_m and trailing_m.group(1).upper() in _ITALIAN_PROV_SIGLE:
                cleaned = cleaned[: trailing_m.start()].strip()
            if _name_variants(cleaned) & target_variants:
                return True
        return False

    norm_addr = normalize_text(address_str)
    for variant in target_variants:
        if re.search(rf"(?<!\w){re.escape(variant)}(?!\w)", norm_addr):
            return True
    return False


def _candidate_matches_municipality(
    candidate: dict[str, Any],
    municipality: MunicipalityRef,
) -> bool:
    attrs = candidate.get("attributes") or {}

    # Check explicit city attribute if provided (supports bilingual e.g. Bolzano/Bozen)
    city_attr = (
        attrs.get("City")
        or attrs.get("Comune")
        or attrs.get("COMUNE")
        or attrs.get("comune")
        or attrs.get("PlaceName")
    )
    if (
        city_attr is not None
        and str(city_attr).strip()
        and not _names_match_bilingual(str(city_attr), municipality.comune)
    ):
        return False

    # Check province/sigla attribute if provided
    subregion = (
        attrs.get("Subregion")
        or attrs.get("Provincia")
        or attrs.get("PROVINCIA")
        or attrs.get("Sigla")
    )
    if subregion is not None and str(subregion).strip():
        sub_str = str(subregion).strip()
        if len(sub_str) == 2 and sub_str.isalpha():
            if not _sigla_matches_municipality(
                sub_str,
                municipality,
                allow_sardegna_fallback=True,
            ):
                return False
        else:
            sub_variants = _name_variants(sub_str)
            prov_variants = _name_variants(municipality.provincia)
            is_sardegna_prov = normalize_text(municipality.regione) == "sardegna" and bool(
                sub_variants & _SARDEGNA_PROVINCE_NAMES
            )
            if not (sub_variants & prov_variants) and not is_sardegna_prov:
                return False

    # Cross-check address string if present (strip ArcGIS '<br>...' HTML metadata suffix)
    address_str = _strip_html_suffix(str(candidate.get("address") or attrs.get("Match_addr") or ""))
    if address_str:
        addr_sigla = _extract_sigla_from_text(address_str)
        if addr_sigla is not None and not _sigla_matches_municipality(
            addr_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            return False
        if city_attr is None and not _address_contains_municipality_segment(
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
    """Verify Stage 4 candidate street AND civic number consistency."""
    attrs = candidate.get("attributes") or {}
    address_str = _strip_html_suffix(str(candidate.get("address") or attrs.get("Match_addr") or ""))

    cand_street = ""
    cand_civic: CivicKey | None = None

    if address_str:
        cand_street, cand_civic = _extract_street_and_civic_from_text(address_str, municipality)

    if not cand_street:
        raw_st = (
            attrs.get("StAddr")
            or attrs.get("StName")
            or attrs.get("StreetName")
            or attrs.get("Street")
            or attrs.get("Thoroughfare")
        )
        if raw_st is not None and str(raw_st).strip():
            pre_type = attrs.get("StPreType") or attrs.get("DUG") or ""
            cand_street = f"{pre_type} {raw_st}".strip()

    if cand_civic is None:
        raw_num = attrs.get("AddNum") or attrs.get("HouseNumber") or attrs.get("Civico")
        if raw_num is not None and str(raw_num).strip():
            cand_civic = _try_normalize_civico(str(raw_num).strip())

    if cand_street:
        score = max(
            street_match_score(expected_street, cand_street),
            street_match_score(stage2_street, cand_street),
        )
        if score < 0.75:
            return False

    return not (cand_civic is not None and cand_civic != civic_key)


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


def _map_agcom_csv_headers(fieldnames: Sequence[str | None]) -> dict[str, str]:
    """Pre-compute logical column -> raw CSV header mapping once per CSV file."""
    norm_to_raw: dict[str, str] = {}
    for field in fieldnames:
        if field is None:
            continue
        norm = normalize_text(field)
        if norm and norm not in norm_to_raw:
            norm_to_raw[norm] = field

    missing = sorted(_AGCOM_REQUIRED_COLUMNS - set(norm_to_raw))
    if missing:
        raise ValueError(f"AGCOM municipal CSV missing required columns: {missing}")

    col_map: dict[str, str] = {}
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
    for logical, norm_key in direct_keys.items():
        if norm_key in norm_to_raw:
            col_map[logical] = norm_to_raw[norm_key]

    # Postal address columns: support both short headers and live '(se fornito/disponibile)' forms
    postal_aliases = (
        "indirizzi postali distinti",
        "indirizzi postali distinti se fornito disponibile",
        "indirizzi postali distinti se forniti disponibili",
    )
    for alias in postal_aliases:
        if alias in norm_to_raw:
            col_map["postal_addresses"] = norm_to_raw[alias]
            break
    if "postal_addresses" not in col_map:
        for norm_k, raw_k in norm_to_raw.items():
            if norm_k.startswith("indirizzi postali distinti") and "ftth" not in norm_k:
                col_map["postal_addresses"] = raw_k
                break

    ftth_postal_aliases = (
        "indirizzi postali distinti ftth",
        "indirizzi postali distinti se forniti disponibili ftth",
        "indirizzi postali distinti se fornito disponibile ftth",
        "indirizzi postali distinti ftth se forniti disponibili",
        "indirizzi postali distinti ftth se fornito disponibile",
    )
    for alias in ftth_postal_aliases:
        if alias in norm_to_raw:
            col_map["ftth_postal_addresses"] = norm_to_raw[alias]
            break
    if "ftth_postal_addresses" not in col_map:
        for norm_k, raw_k in norm_to_raw.items():
            if norm_k.startswith("indirizzi postali distinti") and "ftth" in norm_k:
                col_map["ftth_postal_addresses"] = raw_k
                break

    return col_map


def _parse_agcom_municipal_csv(data: bytes) -> dict[str, dict[str, Any]]:
    text = _decode_csv_bytes(data)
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
            "ftth_coverage_desi_pct": _parse_italian_pct(raw_row.get(desi_col)),
            "ftth_coverage_20m_pct": (
                _parse_italian_pct(raw_row.get(cov20_col)) if cov20_col else None
            ),
            "desi_confidence": _clean_dash(raw_row.get(conf_col)) if conf_col else None,
            "resident_households": (
                _parse_italian_int(raw_row.get(res_hh_col)) if res_hh_col else None
            ),
            "ftth_households": (
                _parse_italian_int(raw_row.get(ftth_hh_col)) if ftth_hh_col else None
            ),
            "postal_addresses": (
                _parse_italian_int(raw_row.get(postal_col)) if postal_col else None
            ),
            "ftth_postal_addresses": (
                _parse_italian_int(raw_row.get(ftth_postal_col)) if ftth_postal_col else None
            ),
            "grid_20m_cells": _parse_italian_int(raw_row.get(grid_col)) if grid_col else None,
            "ftth_grid_20m_cells": (
                _parse_italian_int(raw_row.get(ftth_grid_col)) if ftth_grid_col else None
            ),
            "details": {
                "ftth_households_20m": (
                    _parse_italian_int(raw_row.get(ftth_hh20_col)) if ftth_hh20_col else None
                ),
                "fttc_grid_20m_cells": (
                    _parse_italian_int(raw_row.get(fttc_grid_col)) if fttc_grid_col else None
                ),
            },
        }
    if not rows_by_istat:
        raise ValueError("AGCOM municipal CSV contains no valid municipality rows")
    return rows_by_istat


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
        self._csv_digest: bytes | None = None
        self._loaded_mtime_size: tuple[float, int] | None = None
        self._loaded_expires_at: float = 0.0
        self._pending_parsed: tuple[bytes, dict[str, dict[str, Any]], dict[str, Any]] | None = None
        self._municipal_index: dict[str, dict[str, Any]] = {}
        self._municipal_meta: dict[str, Any] = {}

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
            results = payload.get("results") or []
            for item in results:
                if item.get("type") != "CSV":
                    continue
                title = str(item.get("title") or "").strip()
                match = REPORTISTICA_TITLE_RE.fullmatch(title)
                if not match:
                    continue
                aammgg = match.group(1)
                item_id = str(item.get("id") or "").strip()
                if item_id and aammgg > best_aammgg:
                    best_aammgg = aammgg
                    best_item_id = item_id
                    best_title = title

            next_start = payload.get("nextStart")
            if not results or not isinstance(next_start, int) or next_start <= 0:
                break
            start = next_start

        if not best_item_id:
            raise ValueError("No AGCOM 'Reportistica AAMMGG Comuni' CSV found in ArcGIS search")

        return best_item_id, best_title, _aammgg_to_iso_date(best_aammgg)

    async def _fetch_latest_municipal_csv(self) -> bytes:
        item_id, title, data_date = await self._discover_latest_reportistica()
        csv_bytes = await fetch_bytes_limited(
            self._client,
            "GET",
            AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id=item_id),
            max_bytes=MAX_HTTP_BYTES,
        )
        # Validate and parse CSV once in a worker thread before bundling metadata atomically
        parsed_index = await asyncio.to_thread(_parse_agcom_municipal_csv, csv_bytes)
        meta: dict[str, Any] = {
            "item_id": item_id,
            "title": title,
            "data_date": data_date,
        }
        bundled = _pack_agcom_csv_bundle(csv_bytes, meta)
        self._pending_parsed = (bundled, parsed_index, meta)
        return bundled

    def _read_cached_meta(self) -> dict[str, Any]:
        cached = self._cache.get(AGCOM_META_CACHE_KEY, AGCOM_CSV_TTL_SECONDS)
        if cached is None:
            return {}
        try:
            parsed = json.loads(cached[0].decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    async def _ensure_municipal_loaded(self) -> list[str]:
        if self._municipal_index and time.monotonic() < self._loaded_expires_at:
            current_stat = await asyncio.to_thread(
                self._cache.get_mtime_and_size, AGCOM_CSV_CACHE_KEY
            )
            if current_stat == self._loaded_mtime_size:
                return []

        raw_blob, is_stale, stale_age = await self._cache.get_or_fetch(
            AGCOM_CSV_CACHE_KEY,
            AGCOM_CSV_TTL_SECONDS,
            self._fetch_latest_municipal_csv,
        )
        digest = hashlib.sha256(raw_blob).digest()
        if self._csv_digest != digest:
            pending = self._pending_parsed
            if pending is not None and pending[0] is raw_blob:
                self._municipal_index = pending[1]
                self._municipal_meta = pending[2]
                self._pending_parsed = None
            else:
                bundled_meta, csv_bytes = _unpack_agcom_csv_bundle(raw_blob)
                self._municipal_index = await asyncio.to_thread(
                    _parse_agcom_municipal_csv, csv_bytes
                )
                if bundled_meta is not None:
                    self._municipal_meta = bundled_meta
                else:
                    self._municipal_meta = await asyncio.to_thread(self._read_cached_meta)
            self._csv_digest = digest

        if not is_stale:
            stat = await asyncio.to_thread(self._cache.get_mtime_and_size, AGCOM_CSV_CACHE_KEY)
            self._loaded_mtime_size = stat
            if stat is not None:
                remaining = max(0.0, AGCOM_CSV_TTL_SECONDS - max(0.0, time.time() - stat[0]))
                self._loaded_expires_at = time.monotonic() + remaining
            else:
                self._loaded_expires_at = time.monotonic() + AGCOM_CSV_TTL_SECONDS
        else:
            self._loaded_expires_at = 0.0
            self._loaded_mtime_size = None

        if is_stale:
            return [f"AGCOM municipal dataset served from stale cache (age: {int(stale_age)}s)."]
        return []

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> AgcomMunicipalStats:
        """Return official AGCOM municipal FTTH coverage statistics."""
        try:
            caveats = await self._ensure_municipal_loaded()
        except Exception as exc:
            logger.warning("AGCOM municipal fetch failed (%s)", type(exc).__name__)
            return AgcomMunicipalStats(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        meta = self._municipal_meta
        record = self._municipal_index.get(municipality.codice_istat)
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

    async def _check_address_uncached(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> CivicSourceResult:
        # Stage 1: Municipality suggest
        s1_payload = await self._post_geocode_json(
            AGCOM_SUGGEST_URL,
            {"text": municipality.comune, "maxSuggestions": "10", "f": "json"},
        )
        s1 = _select_stage1_municipality(s1_payload.get("suggestions") or [], municipality)
        if s1 is None:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura geocoder did not match municipality."],
            )
        s1_text = str(s1["text"]).strip().rstrip(" ,")
        s1_key = str(s1["magicKey"])

        # Stage 2: Street suggest inside municipality (with fallback street query variants)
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
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura geocoder did not match street inside municipality."],
            )
        s2_text = str(s2["text"]).strip().rstrip(" ,")
        s2_key = str(s2["magicKey"])
        stage2_street = _extract_street_from_stage2(s2_text, s1_text, municipality)

        # Build optional pre-slash bilingual Stage 2 prefix (e.g. "Bolzano, VIA MUSEO")
        alt_s2_text: str | None = None
        if "," in s2_text:
            s2_muni_prefix, s2_rest = s2_text.split(",", 1)
            if "/" in s2_muni_prefix:
                pre_slash = s2_muni_prefix.split("/", 1)[0].strip()
                if pre_slash:
                    alt_s2_text = f"{pre_slash},{s2_rest}"

        # Stage 3: Exact 3-tuple civic number suggest with base_number & bilingual pre-slash retries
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
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura geocoder did not find an exact civic number match."],
            )
        s3_text = str(s3["text"]).strip()
        s3_key = str(s3["magicKey"])

        # Stage 4: findAddressCandidates with magicKey + cross-city & street/civic verification
        cand_payload = await self._post_geocode_json(
            AGCOM_FIND_CANDIDATES_URL,
            {
                "SingleLine": s3_text,
                "magicKey": s3_key,
                "outFields": "*",
                "f": "json",
            },
        )
        candidates = cand_payload.get("candidates") or []
        if not candidates:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura findAddressCandidates returned no candidates."],
            )

        candidate: dict[str, Any] | None = None
        saw_city_mismatch = False
        for cand in candidates:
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
            candidate = cand
            break

        if candidate is None:
            caveat = (
                "Rejected AGCOM Visura candidate due to cross-city municipality mismatch."
                if saw_city_mismatch
                else "Rejected AGCOM Visura candidate due to street or civic number mismatch."
            )
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=[caveat],
            )

        cand_attrs = candidate.get("attributes") or {}
        agcom_ids = cand_attrs.get("AgcomIds")
        nested_grid_id = agcom_ids.get("gridid_20m") if isinstance(agcom_ids, dict) else None
        raw_grid_id = _clean_dash(
            nested_grid_id
            or cand_attrs.get("Identificativo cella 20 metri")
            or cand_attrs.get("key_str_grid_20")
        )
        grid_id = (
            raw_grid_id
            if raw_grid_id is not None and _SAFE_GRID_ID_RE.fullmatch(raw_grid_id)
            else None
        )

        location = candidate.get("location") or {}
        loc_x = _parse_optional_float(location.get("x"))
        loc_y = _parse_optional_float(location.get("y"))
        has_valid_loc = (
            loc_x is not None and loc_y is not None and not (loc_x == 0.0 and loc_y == 0.0)
        )

        # Stage 5: Grid20 MapServer/0/query
        query_params: dict[str, str] = {
            "outFields": "*",
            "returnGeometry": "false",
            "f": "json",
        }
        if grid_id is not None:
            query_params["where"] = f"key_str_grid_20='{grid_id}'"
        elif has_valid_loc and loc_x is not None and loc_y is not None:
            in_sr = "3857" if (abs(loc_x) > 180.0 or abs(loc_y) > 90.0) else "4326"
            query_params.update(
                {
                    "geometry": json.dumps({"x": loc_x, "y": loc_y}),
                    "geometryType": "esriGeometryPoint",
                    "inSR": in_sr,
                    "spatialRel": "esriSpatialRelIntersects",
                }
            )
        else:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura candidate lacked both 20m grid ID and coordinates."],
            )

        grid_raw = await fetch_bytes_limited(
            self._client,
            "GET",
            AGCOM_GRID20_QUERY_URL,
            max_bytes=MAX_HTTP_BYTES,
            params=query_params,
        )
        grid_payload = _raise_if_arcgis_error(
            json.loads(grid_raw.decode("utf-8")),
            "grid20 query",
        )
        features = grid_payload.get("features") or []
        if not features:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                grid_20m_id=grid_id,
                caveats=["AGCOM 20m grid query returned no feature for this address."],
            )

        attrs = features[0].get("attributes") or {}
        return self._build_civic_result(attrs, fallback_grid_id=grid_id, loc_x=loc_x, loc_y=loc_y)

    def _build_civic_result(
        self,
        attrs: dict[str, Any],
        *,
        fallback_grid_id: str | None,
        loc_x: float | None,
        loc_y: float | None,
    ) -> CivicSourceResult:
        ftth_best = _clean_dash(attrs.get("ftth_best"))
        fttc_best = _clean_dash(attrs.get("fttc_best"))
        ftth_wholesalers = _parse_wholesalers(_clean_dash(attrs.get("infrastruttura_ftthb_all")))
        vdsl_wholesalers = _parse_wholesalers(_clean_dash(attrs.get("infrastruttura_vdsl_all")))
        fwa_count = _parse_italian_int(attrs.get("n_infrastrutture_totali_fwa")) or 0
        mobile_4g_count = _parse_italian_int(attrs.get("n_infrastrutture_totali_4g"))
        mobile_5g_count = _parse_italian_int(attrs.get("n_infrastrutture_totali_5g"))
        mobile_5gdss_count = _parse_italian_int(attrs.get("n_infrastrutture_totali_5gdss"))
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

        lat = _parse_optional_float(attrs.get("lat"))
        lon = _parse_optional_float(attrs.get("lon"))
        if not _is_valid_wgs84(lat, lon):
            if _is_valid_wgs84(loc_y, loc_x):
                lat, lon = loc_y, loc_x
            else:
                lat, lon = None, None
        coordinates = (
            Coordinates(lat=lat, lon=lon) if (lat is not None and lon is not None) else None
        )

        grid_20m_id = _clean_dash(attrs.get("key_str_grid_20")) or fallback_grid_id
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
        except Exception as exc:
            logger.warning("AGCOM Visura lookup failed (%s)", type(exc).__name__)
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="error",
                ftth_status="unknown",
                best_technology="UNKNOWN",
                error=f"{type(exc).__name__}: {exc}",
            )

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
    "AGCOM_META_CACHE_KEY",
    "AGCOM_SUGGEST_URL",
    "REPORTISTICA_TITLE_RE",
    "AgcomClient",
]
