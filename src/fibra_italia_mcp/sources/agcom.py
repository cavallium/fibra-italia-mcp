"""AGCOM Broadband Map municipal CSV and Visura 20m civic-grid adapter."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import re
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
    normalize_civico,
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

REPORTISTICA_TITLE_RE = re.compile(r"^Reportistica (\d{6}) Comuni$")
_SIGLA_PARENS_RE = re.compile(r"\(([A-Za-z]{2})\)")
_SIGLA_COMMA_RE = re.compile(r",\s*([A-Za-z]{2})(?:\s*,|\s*$)")
_SAFE_GRID_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _decode_csv_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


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
        return float(cleaned)
    except ValueError:
        return None


def _parse_italian_int(value: Any) -> int | None:
    s = _clean_dash(value)
    if s is None:
        return None
    cleaned = s.replace(" ", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif cleaned.count(".") >= 1 and all(len(p) == 3 for p in cleaned.split(".")[1:]):
        cleaned = cleaned.replace(".", "")
    try:
        return round(float(cleaned))
    except ValueError:
        return None


def _parse_optional_float(value: Any) -> float | None:
    s = _clean_dash(value)
    if s is None:
        return None
    cleaned = s.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _aammgg_to_iso_date(aammgg: str) -> str:
    return f"20{aammgg[0:2]}-{aammgg[2:4]}-{aammgg[4:6]}"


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
    m = _SIGLA_PARENS_RE.search(text)
    if m:
        return m.group(1).upper()
    m = _SIGLA_COMMA_RE.search(text)
    if m:
        return m.group(1).upper()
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
    norm_comune = normalize_text(municipality.comune)
    norm_prov = normalize_text(municipality.provincia)

    # Pass 1: exact normalized comune + exact sigla or provincia name
    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue
        sug_comune = normalize_text(_extract_comune_from_suggestion(text))
        if sug_comune != norm_comune:
            continue
        sug_sigla = _extract_sigla_from_text(text)
        if sug_sigla == municipality.sigla_provincia.upper() or (
            norm_prov and norm_prov in normalize_text(text)
        ):
            return sug

    # Pass 2: bounded Sardegna sigla-set fallback when regione == Sardegna
    if normalize_text(municipality.regione) == "sardegna":
        sardegna_matches: list[dict[str, Any]] = []
        for sug in suggestions:
            text = str(sug.get("text", "")).strip()
            if not text or not sug.get("magicKey"):
                continue
            sug_comune = normalize_text(_extract_comune_from_suggestion(text))
            sug_sigla = _extract_sigla_from_text(text)
            if sug_comune == norm_comune and sug_sigla in SARDEGNA_PROV_SIGLE:
                sardegna_matches.append(sug)
        if len(sardegna_matches) == 1:
            return sardegna_matches[0]

    # Pass 3: unique suggestion with exact normalized comune and no conflicting sigla
    no_sigla_matches: list[dict[str, Any]] = []
    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue
        if _extract_sigla_from_text(text) is None and normalize_text(text) == norm_comune:
            no_sigla_matches.append(sug)
    if len(no_sigla_matches) == 1:
        return no_sigla_matches[0]

    return None


def _extract_street_from_stage2(
    text: str,
    stage1_text: str,
    municipality: MunicipalityRef,
) -> str:
    stripped = text.strip()
    if stripped.lower().startswith(stage1_text.lower()):
        remainder = stripped[len(stage1_text) :].strip(" ,;-")
        if remainder:
            return remainder

    norm_comune = normalize_text(municipality.comune)
    norm_regione = normalize_text(municipality.regione)
    parts = [p.strip() for p in stripped.split(",") if p.strip()]
    kept: list[str] = []
    for part in parts:
        part_clean = _SIGLA_PARENS_RE.sub("", part).strip()
        part_norm = normalize_text(part_clean)
        if not part_norm:
            continue
        if part_norm in {norm_comune, norm_regione}:
            continue
        if len(part_clean) == 2 and part_clean.upper() == municipality.sigla_provincia.upper():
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


def _extract_civic_key_from_stage3(text: str, stage2_text: str) -> CivicKey | None:
    stripped = text.strip()
    if stripped.lower().startswith(stage2_text.lower()):
        remainder = stripped[len(stage2_text) :].lstrip(" ,;-").strip()
        if remainder:
            try:
                return normalize_civico(remainder)
            except ValueError:
                pass

    # Fallback: check trailing comma segment or parse street + civico
    parts = [p.strip() for p in stripped.split(",") if p.strip()]
    if parts:
        for segment in (parts[-1], parts[0]):
            try:
                return normalize_civico(segment)
            except ValueError:
                parsed = parse_address_and_civico(segment)
                if parsed.civic_key is not None:
                    return parsed.civic_key
    return None


def _select_stage3_civic(
    suggestions: list[dict[str, Any]],
    civic_key: CivicKey,
    stage2_text: str,
) -> dict[str, Any] | None:
    for sug in suggestions:
        text = str(sug.get("text", "")).strip()
        if not text or not sug.get("magicKey"):
            continue
        cand_key = _extract_civic_key_from_stage3(text, stage2_text)
        if cand_key is not None and cand_key == civic_key:
            return sug
    return None


def _candidate_matches_municipality(
    candidate: dict[str, Any],
    municipality: MunicipalityRef,
) -> bool:
    attrs = candidate.get("attributes") or {}
    norm_target = normalize_text(municipality.comune)

    # Check explicit city attribute if provided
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
        and normalize_text(str(city_attr)) != norm_target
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
            norm_sub = normalize_text(sub_str)
            norm_prov = normalize_text(municipality.provincia)
            if norm_sub != norm_prov and normalize_text(municipality.regione) != "sardegna":
                return False

    # Cross-check address string if neither explicit city nor subregion was present
    address_str = str(candidate.get("address") or attrs.get("Match_addr") or "").strip()
    if address_str:
        addr_sigla = _extract_sigla_from_text(address_str)
        if addr_sigla is not None and not _sigla_matches_municipality(
            addr_sigla,
            municipality,
            allow_sardegna_fallback=True,
        ):
            return False
        if city_attr is None:
            norm_addr = normalize_text(address_str)
            if norm_target not in norm_addr:
                return False

    return True


_AGCOM_REQUIRED_COLUMNS: frozenset[str] = frozenset({"pro com", "copertura ftth desi"})


def _raise_if_arcgis_error(payload: Any, context: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Unexpected non-object JSON from AGCOM {context}")
    err = payload.get("error")
    if err:
        if isinstance(err, dict):
            code = err.get("code")
            message = err.get("message") or str(err)
            raise RuntimeError(f"ArcGIS error in {context} (code={code}): {message}")
        raise RuntimeError(f"ArcGIS error in {context}: {err}")
    return payload


def _parse_agcom_municipal_csv(data: bytes) -> dict[str, dict[str, Any]]:
    text = _decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if not reader.fieldnames:
        raise ValueError("AGCOM municipal CSV contains no header row")

    norm_fields = {normalize_text(field) for field in reader.fieldnames if field is not None}
    missing = sorted(_AGCOM_REQUIRED_COLUMNS - norm_fields)
    if missing:
        raise ValueError(f"AGCOM municipal CSV missing required columns: {missing}")

    rows_by_istat: dict[str, dict[str, Any]] = {}
    for raw_row in reader:
        norm_row: dict[str, str] = {
            normalize_text(k): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        pro_com_raw = norm_row.get("pro com", "")
        if not pro_com_raw:
            continue
        try:
            codice_istat = normalize_istat_code(pro_com_raw)
        except ValueError:
            continue

        rows_by_istat[codice_istat] = {
            "ftth_coverage_desi_pct": _parse_italian_pct(
                norm_row.get("copertura ftth desi")
            ),
            "ftth_coverage_20m_pct": _parse_italian_pct(
                norm_row.get("copertura ftth 20m")
            ),
            "desi_confidence": _clean_dash(norm_row.get("confidenza desi")),
            "resident_households": _parse_italian_int(
                norm_row.get("famiglie residenti calcolato")
            ),
            "ftth_households": _parse_italian_int(
                norm_row.get("famiglie raggiunte ftth calcolato")
            ),
            "postal_addresses": _parse_italian_int(
                norm_row.get("indirizzi postali distinti")
            ),
            "ftth_postal_addresses": _parse_italian_int(
                norm_row.get("indirizzi postali distinti ftth")
            ),
            "grid_20m_cells": _parse_italian_int(
                norm_row.get("celle 20m x 20m raggiunte")
            ),
            "ftth_grid_20m_cells": _parse_italian_int(
                norm_row.get("celle 20m x 20m raggiunte ftth")
            ),
            "details": {
                "ftth_households_20m": _parse_italian_int(
                    norm_row.get("famiglie raggiunte ftth 20 m calcolato")
                ),
                "fttc_grid_20m_cells": _parse_italian_int(
                    norm_row.get("celle 20m x 20m raggiunte fttc")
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
        civic_cache: TTLLRUCache[str, CivicSourceResult] | None = None,
    ) -> None:
        self._client = client
        self._cache = cache
        self._civic_cache: TTLLRUCache[str, CivicSourceResult] = (
            civic_cache
            if civic_cache is not None
            else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
        )
        self._csv_digest: bytes | None = None
        self._municipal_index: dict[str, dict[str, Any]] = {}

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
        # Validate CSV schema & rows before writing metadata or persisting to DiskCache
        _parse_agcom_municipal_csv(csv_bytes)
        meta = {
            "item_id": item_id,
            "title": title,
            "data_date": data_date,
        }
        self._cache.put(AGCOM_META_CACHE_KEY, json.dumps(meta).encode("utf-8"))
        return csv_bytes

    def _read_cached_meta(self) -> dict[str, Any]:
        cached = self._cache.get(AGCOM_META_CACHE_KEY, AGCOM_CSV_TTL_SECONDS)
        if cached is None:
            return {}
        try:
            parsed = json.loads(cached[0].decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> AgcomMunicipalStats:
        """Return official AGCOM municipal FTTH coverage statistics."""
        try:
            raw_csv, is_stale, stale_age = await self._cache.get_or_fetch(
                AGCOM_CSV_CACHE_KEY,
                AGCOM_CSV_TTL_SECONDS,
                self._fetch_latest_municipal_csv,
            )
            digest = hashlib.sha256(raw_csv).digest()
            if self._csv_digest != digest:
                self._municipal_index = _parse_agcom_municipal_csv(raw_csv)
                self._csv_digest = digest
        except Exception as exc:
            logger.warning("AGCOM municipal fetch failed (%s)", type(exc).__name__)
            return AgcomMunicipalStats(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        meta = self._read_cached_meta()
        caveats: list[str] = []
        if is_stale:
            caveats.append(
                f"AGCOM municipal dataset served from stale cache (age: {int(stale_age)}s)."
            )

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

        # Stage 2: Street suggest inside municipality
        s2_payload = await self._post_geocode_json(
            AGCOM_SUGGEST_URL,
            {
                "text": f"{s1_text}, {street}",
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
        if s2 is None:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura geocoder did not match street inside municipality."],
            )
        s2_text = str(s2["text"]).strip().rstrip(" ,")
        s2_key = str(s2["magicKey"])

        # Stage 3: Exact 3-tuple civic number suggest
        civic_query = _format_civic_query(civic_key)
        s3_payload = await self._post_geocode_json(
            AGCOM_SUGGEST_URL,
            {
                "text": f"{s2_text}, {civic_query}",
                "magicKey": s2_key,
                "maxSuggestions": "10",
                "f": "json",
            },
        )
        s3 = _select_stage3_civic(s3_payload.get("suggestions") or [], civic_key, s2_text)
        if s3 is None:
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=["AGCOM Visura geocoder did not find an exact civic number match."],
            )
        s3_text = str(s3["text"]).strip()
        s3_key = str(s3["magicKey"])

        # Stage 4: findAddressCandidates with magicKey + cross-city verification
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
        candidate = candidates[0]
        if not _candidate_matches_municipality(candidate, municipality):
            return CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="not_found",
                caveats=[
                    "Rejected AGCOM Visura candidate due to cross-city municipality mismatch."
                ],
            )

        cand_attrs = candidate.get("attributes") or {}
        grid_id = _clean_dash(
            cand_attrs.get("Identificativo cella 20 metri")
            or cand_attrs.get("key_str_grid_20")
        )
        location = candidate.get("location") or {}
        loc_x = _parse_optional_float(location.get("x"))
        loc_y = _parse_optional_float(location.get("y"))

        # Stage 5: Grid20 MapServer/0/query
        query_params: dict[str, str] = {
            "outFields": "*",
            "returnGeometry": "false",
            "f": "json",
        }
        if grid_id is not None and _SAFE_GRID_ID_RE.fullmatch(grid_id):
            query_params["where"] = f"key_str_grid_20='{grid_id}'"
        elif loc_x is not None and loc_y is not None:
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
        speed_down_exp = _parse_optional_float(attrs.get("speed_down_exp"))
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
        if (lat is None or lon is None) and (
            loc_y is not None
            and loc_x is not None
            and -90.0 <= loc_y <= 90.0
            and -180.0 <= loc_x <= 180.0
        ):
            lat, lon = loc_y, loc_x
        coordinates = (
            Coordinates(lat=lat, lon=lon) if (lat is not None and lon is not None) else None
        )

        grid_20m_id = _clean_dash(attrs.get("key_str_grid_20")) or fallback_grid_id
        data_date = _clean_dash(attrs.get("wired_data"))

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
            f"{municipality.codice_istat}|{normalize_street(street)}|"
            f"{civic_key.base_number}|{civic_key.exponent}|{civic_key.color}"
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
