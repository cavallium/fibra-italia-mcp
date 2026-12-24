"""Infratel Banda Ultralarga (BUL) municipal white-area adapter (municipal only)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import httpx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import BulMunicipalStats, MunicipalityRef
from fibra_italia_mcp.normalization import (
    bilingual_name_variants,
    canonicalize_region_name,
    is_ascii_digits,
    normalize_iso_date,
    normalize_text,
)
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, fetch_bytes_limited

logger = logging.getLogger(__name__)

BUL_BASE_URL: str = "https://bandaultralarga.italia.it/wp-json/bul/v1"
BUL_REGIONS_URL: str = f"{BUL_BASE_URL}/regions"
BUL_REGION_CITIES_URL: str = f"{BUL_BASE_URL}/region/{{region_id}}/cities"
BUL_CITY_URL: str = f"{BUL_BASE_URL}/city/{{city_id}}"

BUL_REGIONS_CACHE_KEY: str = "bul_regions.json"
BUL_TTL_SECONDS: float = 24 * 3600.0
_RESOLVED_CITY_IDS_MAXSIZE: int = 512

_PLACEHOLDER_SENTINELS: frozenset[str] = frozenset(
    {"-", "--", "\u2014", "\u2013", "n/a", "na", "null", "none"}
)
_NAME_PLACEHOLDER_SENTINELS: frozenset[str] = frozenset(
    {"-", "--", "\u2014", "\u2013", "n/a", "na", "null"}
)
_SAFE_BUL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_STATUS_KEYS: tuple[str, ...] = ("status", "stato", "state", "label", "value", "name")


def _clean_str(value: Any) -> str | None:
    """Extract a non-empty stripped string only from finite scalar non-bool non-sentinel values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not isinstance(value, (str, int, float)):
        return None
    s = str(value).strip()
    if not s or s.lower() in _PLACEHOLDER_SENTINELS:
        return None
    return s


def _clean_name_str(value: Any) -> str | None:
    """Extract a place name (accepting real municipality names like 'None', TO)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not isinstance(value, (str, int, float)):
        return None
    s = str(value).strip()
    if not s or s.lower() in _NAME_PLACEHOLDER_SENTINELS:
        return None
    return s


def _clean_bul_id(value: Any) -> str | None:
    """Extract a strict URL/cache-safe BUL region_id or city_id, rejecting bools and traversal."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer() or value < 0:
            return None
        s = str(int(value))
    elif isinstance(value, int):
        if value < 0:
            return None
        s = str(value)
    elif isinstance(value, str):
        s = value.strip()
    else:
        return None
    if (
        not s
        or s.startswith("-")
        or s.lower() in _PLACEHOLDER_SENTINELS
        or not _SAFE_BUL_ID_RE.fullmatch(s)
    ):
        return None
    return s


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


def _clean_status(value: Any, *, _depth: int = 0) -> str | None:
    """Extract status label from a scalar or recursively nested dict status object."""
    if _depth > 4:
        return None
    if isinstance(value, dict):
        for key in _STATUS_KEYS:
            if key in value:
                cleaned = _clean_status(value[key], _depth=_depth + 1)
                if cleaned is not None:
                    return cleaned
        return None
    return _clean_str(value)


def _clean_date(value: Any) -> str | None:
    raw = _clean_str(value)
    if raw is None:
        return None
    # Auto-detect: .NET AM/PM & 2-digit M/D/YY parse month-first; 4-digit DD/MM/YYYY day-first.
    return normalize_iso_date(raw)


def _autonomous_province_role(municipality: MunicipalityRef) -> str | None:
    """Return 'pa bolzano' or 'pa trento' for Trentino-Alto Adige autonomous provinces."""
    sigla = municipality.sigla_provincia.strip().upper()
    if sigla == "BZ":
        return "pa bolzano"
    if sigla == "TN":
        return "pa trento"
    canon_reg = canonicalize_region_name(municipality.regione)
    if municipality.codice_regione != "04" and canon_reg not in {
        "trentino alto adige",
        "pa bolzano",
        "pa trento",
    }:
        return None
    prov_norm = normalize_text(municipality.provincia)
    if "bolzano" in prov_norm or "bozen" in prov_norm:
        return "pa bolzano"
    if "trento" in prov_norm:
        return "pa trento"
    return None


def _regions_match(
    candidate_region: str,
    municipality: MunicipalityRef,
) -> bool:
    cand_canon = canonicalize_region_name(candidate_region)
    target_canon = canonicalize_region_name(municipality.regione)
    if not cand_canon or not target_canon:
        return False

    pa_role = _autonomous_province_role(municipality)
    if pa_role is not None:
        return cand_canon == pa_role

    if cand_canon in {"pa bolzano", "pa trento"}:
        return False

    if cand_canon == target_canon:
        return True

    cand_variants = bilingual_name_variants(candidate_region)
    target_variants = bilingual_name_variants(municipality.regione)
    return any(
        na == nb or na.startswith(nb) or nb.startswith(na)
        for na in cand_variants
        for nb in target_variants
    )


def _extract_city_properties(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("type") == "FeatureCollection":
        features = payload.get("features")
        if isinstance(features, list) and features and isinstance(features[0], dict):
            props = features[0].get("properties")
            return props if isinstance(props, dict) else None
        return None
    if payload.get("type") == "Feature":
        props = payload.get("properties")
        return props if isinstance(props, dict) else None
    props = payload.get("properties")
    if isinstance(props, dict):
        return props
    if "work_progress" in payload or "pcn" in payload or "city_id" in payload:
        return payload
    return None


def _extract_pcn_status(pcn: Any) -> str | None:
    if isinstance(pcn, str):
        return _clean_str(pcn)
    if isinstance(pcn, dict):
        return _clean_status(pcn)
    if isinstance(pcn, list) and pcn:
        statuses = [_extract_pcn_status(item) for item in pcn]
        non_empty = [s for s in statuses if s]
        return "; ".join(dict.fromkeys(non_empty)) if non_empty else None
    return None


def _extract_work_dates(section: Any) -> dict[str, str | None]:
    if not isinstance(section, dict):
        return {
            "status": None,
            "plan_start": None,
            "plan_end": None,
            "actual_start": None,
            "actual_end": None,
            "operability_date": None,
        }

    raw_plan = section.get("plan")
    plan: dict[str, Any] = raw_plan if isinstance(raw_plan, dict) else {}
    raw_actual = section.get("actual")
    actual: dict[str, Any] = raw_actual if isinstance(raw_actual, dict) else {}
    raw_dates = section.get("dates")
    dates: dict[str, Any] = raw_dates if isinstance(raw_dates, dict) else {}

    status = _first_clean(
        _clean_status,
        section.get("status"),
        section.get("state"),
        section.get("stato"),
    )

    plan_start = _first_clean(
        _clean_date,
        dates.get("data_prevista_avvio_lavori"),
        section.get("data_prevista_avvio_lavori"),
        section.get("plan_start"),
        section.get("planned_start"),
        section.get("scheduled_start"),
        section.get("start_plan"),
        plan.get("start"),
    )
    plan_end = _first_clean(
        _clean_date,
        dates.get("data_prevista_chiusura_lavori"),
        section.get("data_prevista_chiusura_lavori"),
        section.get("plan_end"),
        section.get("planned_end"),
        section.get("scheduled_end"),
        section.get("end_plan"),
        plan.get("end"),
    )
    actual_start = _first_clean(
        _clean_date,
        dates.get("data_apertura_cantiere"),
        dates.get("data_effettiva_avvio_lavori"),
        section.get("data_apertura_cantiere"),
        section.get("data_effettiva_avvio_lavori"),
        section.get("actual_start"),
        section.get("real_start"),
        section.get("start_work"),
        section.get("start_date"),
        actual.get("start"),
    )
    actual_end = _first_clean(
        _clean_date,
        dates.get("data_chiusura_cantiere"),
        dates.get("data_effettiva_chiusura_lavori"),
        section.get("data_chiusura_cantiere"),
        section.get("data_effettiva_chiusura_lavori"),
        section.get("actual_end"),
        section.get("real_end"),
        section.get("end_work"),
        section.get("end_date"),
        actual.get("end"),
    )
    operability_date = _first_clean(
        _clean_date,
        dates.get("data_prevista_operativita"),
        dates.get("data_operativita"),
        dates.get("data_collaudo"),
        section.get("data_prevista_operativita"),
        section.get("data_operativita"),
        section.get("operability_date"),
        section.get("operability"),
        section.get("data_collaudo"),
    )

    return {
        "status": status,
        "plan_start": plan_start,
        "plan_end": plan_end,
        "actual_start": actual_start,
        "actual_end": actual_end,
        "operability_date": operability_date,
    }


def _extract_list_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "items", "regions", "cities", "features"):
            val = payload.get(key)
            if isinstance(val, list):
                items: list[dict[str, Any]] = []
                for entry in val:
                    if isinstance(entry, dict):
                        props = entry.get("properties")
                        items.append(props if isinstance(props, dict) else entry)
                return items
    return []


class _EmptyBulCityBodyError(ValueError):
    """Raised internally when BUL /city/{id} returns HTTP 200 with an empty body."""


def _validate_bul_json_bytes(
    raw: bytes,
    *,
    allow_empty_as_not_found: bool = False,
) -> Any:
    if not raw.strip():
        if allow_empty_as_not_found:
            raise _EmptyBulCityBodyError("BUL city endpoint returned an empty body")
        raise ValueError("BUL API returned an empty response body")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, (dict, list)):
        raise TypeError(f"Expected JSON object or array from BUL API, got {type(payload).__name__}")
    return payload


def _match_region_id(regions_payload: Any, municipality: MunicipalityRef) -> str | None:
    regions = _extract_list_items(regions_payload)
    for reg in regions:
        reg_name = _first_clean(
            _clean_name_str,
            reg.get("name"),
            reg.get("region_name"),
            reg.get("nome"),
            reg.get("denominazione"),
        )
        reg_id = _first_clean(
            _clean_bul_id,
            reg.get("id"),
            reg.get("region_id"),
            reg.get("cod_reg"),
        )
        if reg_name and reg_id is not None and _regions_match(reg_name, municipality):
            return reg_id

    # Live BUL /regions omits region_id="4" (Bolzano, 116 comuni) and lists only "21" (Trento)
    pa_role = _autonomous_province_role(municipality)
    if pa_role == "pa bolzano":
        return "4"
    if pa_role == "pa trento":
        return "21"

    if is_ascii_digits(municipality.codice_regione):
        target_reg_int = str(int(municipality.codice_regione))
        for reg in regions:
            reg_id = _first_clean(
                _clean_bul_id,
                reg.get("id"),
                reg.get("region_id"),
                reg.get("cod_reg"),
            )
            if reg_id == target_reg_int:
                return target_reg_int

    return None


def _match_city_id(cities_payload: Any, municipality: MunicipalityRef) -> str | None:
    target_variants = bilingual_name_variants(municipality.comune)
    for city in _extract_list_items(cities_payload):
        city_name = _first_clean(
            _clean_name_str,
            city.get("name"),
            city.get("city_name"),
            city.get("comune"),
            city.get("nome"),
        )
        cid = _first_clean(
            _clean_bul_id,
            city.get("city_id"),
            city.get("id"),
            city.get("pro_com"),
        )
        if (
            city_name
            and cid is not None
            and bool(bilingual_name_variants(city_name) & target_variants)
        ):
            return cid
    return None


def _build_bul_stats(
    resolved_id: str,
    props: dict[str, Any],
    caveats: list[str],
) -> BulMunicipalStats:
    raw_wp = props.get("work_progress")
    work_progress: dict[str, Any] = raw_wp if isinstance(raw_wp, dict) else {}
    fiber_section = work_progress.get("fiber")
    wireless_section = work_progress.get("wireless")
    fiber = _extract_work_dates(fiber_section)
    wireless = _extract_work_dates(wireless_section)
    pcn_status = _extract_pcn_status(props.get("pcn"))

    details: dict[str, Any] = {}
    if "people_data" in props:
        details["people_data"] = props["people_data"]
    if isinstance(fiber_section, dict) and "all_status" in fiber_section:
        details["fiber_all_status"] = fiber_section["all_status"]
    if isinstance(wireless_section, dict) and "all_status" in wireless_section:
        details["wireless_all_status"] = wireless_section["all_status"]

    return BulMunicipalStats(
        status="ok",
        bul_city_id=resolved_id,
        fiber_status=fiber["status"],
        fiber_plan_start=fiber["plan_start"],
        fiber_plan_end=fiber["plan_end"],
        fiber_actual_start=fiber["actual_start"],
        fiber_actual_end=fiber["actual_end"],
        fiber_operability_date=fiber["operability_date"],
        wireless_status=wireless["status"],
        wireless_plan_start=wireless["plan_start"],
        wireless_plan_end=wireless["plan_end"],
        wireless_actual_start=wireless["actual_start"],
        wireless_actual_end=wireless["actual_end"],
        wireless_operability_date=wireless["operability_date"],
        pcn_status=pcn_status,
        caveats=caveats,
        details=details,
    )


class BulClient:
    """Municipal-only client for Infratel BUL white-area work progress."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache
        self._resolved_city_ids: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def _get_resolved_city_id(self, codice_istat: str) -> str | None:
        entry = self._resolved_city_ids.get(codice_istat)
        if entry is None:
            return None
        expires_at, city_id = entry
        if time.monotonic() >= expires_at:
            self._resolved_city_ids.pop(codice_istat, None)
            return None
        self._resolved_city_ids.move_to_end(codice_istat)
        return city_id

    def _set_resolved_city_id(self, codice_istat: str, city_id: str) -> None:
        now = time.monotonic()
        self._resolved_city_ids[codice_istat] = (now + BUL_TTL_SECONDS, city_id)
        self._resolved_city_ids.move_to_end(codice_istat)
        if len(self._resolved_city_ids) > _RESOLVED_CITY_IDS_MAXSIZE:
            expired = [k for k, (exp, _) in self._resolved_city_ids.items() if now >= exp]
            for k in expired:
                self._resolved_city_ids.pop(k, None)
            while len(self._resolved_city_ids) > _RESOLVED_CITY_IDS_MAXSIZE:
                self._resolved_city_ids.popitem(last=False)

    def _evict_resolved_city_id(self, codice_istat: str) -> None:
        self._resolved_city_ids.pop(codice_istat, None)

    async def _fetch_validated_json_bytes(
        self,
        url: str,
        *,
        allow_empty_as_not_found: bool = False,
        require_non_empty_list: bool = False,
        require_city_properties: bool = False,
    ) -> bytes:
        raw = await fetch_bytes_limited(
            self._client,
            "GET",
            url,
            max_bytes=MAX_HTTP_BYTES,
        )
        payload = _validate_bul_json_bytes(raw, allow_empty_as_not_found=allow_empty_as_not_found)
        if require_city_properties and _extract_city_properties(payload) is None:
            raise _EmptyBulCityBodyError("BUL city endpoint returned no city properties")
        if require_non_empty_list and not _extract_list_items(payload):
            raise ValueError("BUL list endpoint returned an empty list")
        return raw

    async def _fetch_json_cached(
        self,
        cache_key: str,
        url: str,
    ) -> tuple[Any, bool, float]:
        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            cache_key,
            BUL_TTL_SECONDS,
            lambda: self._fetch_validated_json_bytes(
                url,
                allow_empty_as_not_found=False,
                require_non_empty_list=True,
            ),
        )
        return _validate_bul_json_bytes(raw), is_stale, stale_age

    async def _resolve_city_id_from_cached_regions(
        self,
        municipality: MunicipalityRef,
    ) -> str | None:
        """Resolve an alternate BUL city_id strictly from on-disk cached region directories."""
        cached_regions = await asyncio.to_thread(
            self._cache.get, BUL_REGIONS_CACHE_KEY, BUL_TTL_SECONDS
        )
        if cached_regions is None:
            return None
        try:
            regions_payload = _validate_bul_json_bytes(cached_regions[0])
        except (ValueError, TypeError):
            return None

        region_id = _match_region_id(regions_payload, municipality)
        if region_id is None or not _SAFE_BUL_ID_RE.fullmatch(region_id):
            return None

        try:
            cached_cities = await asyncio.to_thread(
                self._cache.get,
                f"bul_region_{region_id}_cities.json",
                BUL_TTL_SECONDS,
            )
        except ValueError:
            return None
        if cached_cities is None:
            return None
        try:
            cities_payload = _validate_bul_json_bytes(cached_cities[0])
        except (ValueError, TypeError):
            return None

        return _match_city_id(cities_payload, municipality)

    async def _resolve_city_id_via_regions(
        self,
        municipality: MunicipalityRef,
    ) -> tuple[str | None, list[str]]:
        caveats: list[str] = []
        regions_payload, is_stale, stale_age = await self._fetch_json_cached(
            BUL_REGIONS_CACHE_KEY,
            BUL_REGIONS_URL,
        )
        if is_stale:
            caveats.append(f"BUL regions index served from stale cache (age: {int(stale_age)}s).")

        region_id = _match_region_id(regions_payload, municipality)
        if region_id is None or not _SAFE_BUL_ID_RE.fullmatch(region_id):
            return None, caveats

        cities_payload, c_stale, c_age = await self._fetch_json_cached(
            f"bul_region_{region_id}_cities.json",
            BUL_REGION_CITIES_URL.format(region_id=region_id),
        )
        if c_stale:
            caveats.append(
                f"BUL region {region_id} cities served from stale cache (age: {int(c_age)}s)."
            )

        return _match_city_id(cities_payload, municipality), caveats

    async def _fetch_city_payload(
        self,
        city_id: str,
    ) -> tuple[dict[str, Any] | None, bool, float]:
        if not _SAFE_BUL_ID_RE.fullmatch(city_id):
            return None, False, 0.0
        url = BUL_CITY_URL.format(city_id=city_id)
        try:
            raw, is_stale, stale_age = await self._cache.get_or_fetch(
                f"bul_city_{city_id}.json",
                BUL_TTL_SECONDS,
                lambda: self._fetch_validated_json_bytes(
                    url,
                    allow_empty_as_not_found=True,
                    require_city_properties=True,
                ),
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None, False, 0.0
            raise
        except _EmptyBulCityBodyError:
            # BUL API returns HTTP 200 with an empty body/payload for unknown/reformed city IDs
            # (and no valid stale cache entry existed to fall back to)
            return None, False, 0.0
        payload = _validate_bul_json_bytes(raw)
        return _extract_city_properties(payload), is_stale, stale_age

    @staticmethod
    def _record_stale_caveat(caveats: list[str], is_stale: bool, stale_age: float) -> None:
        if is_stale:
            caveats.append(f"BUL municipal data served from stale cache (age: {int(stale_age)}s).")

    @staticmethod
    def _alias_caveat(city_id: str, municipality: MunicipalityRef) -> str:
        return (
            f"Resolved BUL historic city_id {city_id} for "
            f"{municipality.comune} (ISTAT {municipality.codice_istat}) "
            "via BUL region directory."
        )

    async def _resolve_and_fetch_city_props(
        self,
        municipality: MunicipalityRef,
    ) -> tuple[str, dict[str, Any] | None, list[str]]:
        primary_id = municipality.pro_com_unpadded
        cached_alias = self._get_resolved_city_id(municipality.codice_istat)
        caveats: list[str] = []

        if cached_alias is not None and cached_alias != primary_id:
            props, is_stale, stale_age = await self._fetch_city_payload(cached_alias)
            if props is not None:
                self._record_stale_caveat(caveats, is_stale, stale_age)
                caveats.append(self._alias_caveat(cached_alias, municipality))
                return cached_alias, props, caveats
            # Stale cached alias no longer resolves -> evict and fall through
            self._evict_resolved_city_id(municipality.codice_istat)

        try:
            props, is_stale, stale_age = await self._fetch_city_payload(primary_id)
            self._record_stale_caveat(caveats, is_stale, stale_age)
        except Exception:
            cached_fb_id = await self._resolve_city_id_from_cached_regions(municipality)
            if cached_fb_id is None or cached_fb_id == primary_id:
                raise
            props, fb_stale, fb_age = await self._fetch_city_payload(cached_fb_id)
            self._record_stale_caveat(caveats, fb_stale, fb_age)
            if props is None:
                raise
            self._set_resolved_city_id(municipality.codice_istat, cached_fb_id)
            caveats.append(self._alias_caveat(cached_fb_id, municipality))
            return cached_fb_id, props, caveats

        if props is not None:
            return primary_id, props, caveats

        fallback_id, fb_caveats = await self._resolve_city_id_via_regions(municipality)
        caveats.extend(fb_caveats)
        if fallback_id is not None and fallback_id != primary_id:
            props, fb_stale, fb_age = await self._fetch_city_payload(fallback_id)
            self._record_stale_caveat(caveats, fb_stale, fb_age)
            if props is not None:
                self._set_resolved_city_id(municipality.codice_istat, fallback_id)
                caveats.append(self._alias_caveat(fallback_id, municipality))
                return fallback_id, props, caveats

        return primary_id, None, caveats

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> BulMunicipalStats:
        """Fetch municipal BUL white-area work progress (never queries civic address-info)."""
        try:
            resolved_id, props, caveats = await self._resolve_and_fetch_city_props(municipality)
            if props is None:
                caveats.append(
                    f"Municipality '{municipality.comune}' ({municipality.codice_istat}) "
                    "was not found in Infratel BUL municipal records."
                )
                return BulMunicipalStats(status="not_found", caveats=caveats)
            return _build_bul_stats(resolved_id, props, caveats)
        except Exception as exc:
            logger.warning("BUL municipal fetch failed (%s)", type(exc).__name__)
            return BulMunicipalStats(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )


__all__ = [
    "BUL_BASE_URL",
    "BUL_CITY_URL",
    "BUL_REGIONS_CACHE_KEY",
    "BUL_REGIONS_URL",
    "BUL_REGION_CITIES_URL",
    "BUL_TTL_SECONDS",
    "BulClient",
]
