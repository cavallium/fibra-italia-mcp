"""Infratel Banda Ultralarga (BUL) municipal white-area adapter (municipal only)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import BulMunicipalStats, MunicipalityRef
from fibra_italia_mcp.normalization import (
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

_VALLE_DAOSTA_ALIASES: frozenset[str] = frozenset(
    {"val d aosta", "valle d aosta", "vallee d aoste"}
)
_PA_BOLZANO_ALIASES: frozenset[str] = frozenset(
    {
        "pa bolzano",
        "p a bolzano",
        "provincia autonoma di bolzano",
        "provincia autonoma bolzano",
        "bolzano",
        "bozen",
        "alto adige",
        "sudtirol",
    }
)
_PA_TRENTO_ALIASES: frozenset[str] = frozenset(
    {
        "pa trento",
        "p a trento",
        "provincia autonoma di trento",
        "provincia autonoma trento",
        "trento",
        "trentino",
    }
)


def _clean_str(value: Any) -> str | None:
    """Extract a non-empty stripped string only from scalar non-bool values."""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (str, int, float)):
        return None
    s = str(value).strip()
    return s if s else None


def _clean_status(value: Any) -> str | None:
    """Extract status label from either a scalar or a nested dict status object."""
    if isinstance(value, dict):
        for key in ("label", "name", "value", "status", "state", "stato"):
            cleaned = _clean_str(value.get(key))
            if cleaned is not None:
                return cleaned
        return None
    return _clean_str(value)


def _clean_date(value: Any) -> str | None:
    raw = _clean_str(value)
    if raw is None:
        return None
    return normalize_iso_date(raw, prefer_day_first=True)


def _name_variants(name: str) -> set[str]:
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


def _regions_match(
    candidate_region: str,
    municipality: MunicipalityRef,
) -> bool:
    cand_variants = _name_variants(candidate_region)
    target_variants = _name_variants(municipality.regione)
    if not cand_variants or not target_variants:
        return False

    # Handle Valle d'Aosta / Val d'Aosta / Vallée d'Aoste aliases
    if (cand_variants & _VALLE_DAOSTA_ALIASES) and (target_variants & _VALLE_DAOSTA_ALIASES):
        return True

    # Handle separate P.A. Bolzano vs P.A. Trento entries in BUL regions list
    sigla = municipality.sigla_provincia.strip().upper()
    prov_norm = normalize_text(municipality.provincia)
    is_bolzano = sigla == "BZ" or "bolzano" in prov_norm or "bozen" in prov_norm
    is_trento = sigla == "TN" or "trento" in prov_norm
    if cand_variants & _PA_BOLZANO_ALIASES:
        return is_bolzano
    if cand_variants & _PA_TRENTO_ALIASES:
        return is_trento

    for na in cand_variants:
        for nb in target_variants:
            if na == nb or na.startswith(nb) or nb.startswith(na):
                return True
    return False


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

    status = (
        _clean_status(section.get("status"))
        or _clean_status(section.get("state"))
        or _clean_status(section.get("stato"))
    )

    plan_start = _clean_date(
        dates.get("data_prevista_avvio_lavori")
        or section.get("data_prevista_avvio_lavori")
        or section.get("plan_start")
        or section.get("planned_start")
        or section.get("scheduled_start")
        or section.get("start_plan")
        or plan.get("start")
    )
    plan_end = _clean_date(
        dates.get("data_prevista_chiusura_lavori")
        or section.get("data_prevista_chiusura_lavori")
        or section.get("plan_end")
        or section.get("planned_end")
        or section.get("scheduled_end")
        or section.get("end_plan")
        or plan.get("end")
    )
    actual_start = _clean_date(
        dates.get("data_apertura_cantiere")
        or dates.get("data_effettiva_avvio_lavori")
        or section.get("data_apertura_cantiere")
        or section.get("data_effettiva_avvio_lavori")
        or section.get("actual_start")
        or section.get("real_start")
        or section.get("start_work")
        or section.get("start_date")
        or actual.get("start")
    )
    actual_end = _clean_date(
        dates.get("data_chiusura_cantiere")
        or dates.get("data_effettiva_chiusura_lavori")
        or section.get("data_chiusura_cantiere")
        or section.get("data_effettiva_chiusura_lavori")
        or section.get("actual_end")
        or section.get("real_end")
        or section.get("end_work")
        or section.get("end_date")
        or actual.get("end")
    )
    operability_date = _clean_date(
        dates.get("data_prevista_operativita")
        or dates.get("data_operativita")
        or dates.get("data_collaudo")
        or section.get("data_prevista_operativita")
        or section.get("data_operativita")
        or section.get("operability_date")
        or section.get("operability")
        or section.get("data_collaudo")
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
        reg_name = _clean_str(
            reg.get("name") or reg.get("region_name") or reg.get("nome") or reg.get("denominazione")
        )
        reg_id_val = reg.get("id") or reg.get("region_id") or reg.get("cod_reg")
        if reg_name and reg_id_val is not None and _regions_match(reg_name, municipality):
            return str(reg_id_val).strip()

    if is_ascii_digits(municipality.codice_regione):
        target_reg_int = str(int(municipality.codice_regione))
        for reg in regions:
            reg_id_val = reg.get("id") or reg.get("region_id") or reg.get("cod_reg")
            if reg_id_val is not None and str(reg_id_val).strip() == target_reg_int:
                return target_reg_int

    return None


def _match_city_id(cities_payload: Any, municipality: MunicipalityRef) -> str | None:
    target_variants = _name_variants(municipality.comune)
    for city in _extract_list_items(cities_payload):
        city_name = _clean_str(
            city.get("name") or city.get("city_name") or city.get("comune") or city.get("nome")
        )
        cid = city.get("city_id") or city.get("id") or city.get("pro_com")
        if city_name and cid is not None and bool(_name_variants(city_name) & target_variants):
            return str(cid).strip()
    return None


class BulClient:
    """Municipal-only client for Infratel BUL white-area work progress."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache
        self._resolved_city_ids: dict[str, str] = {}

    async def _fetch_validated_json_bytes(
        self,
        url: str,
        *,
        allow_empty_as_not_found: bool = False,
    ) -> bytes:
        raw = await fetch_bytes_limited(
            self._client,
            "GET",
            url,
            max_bytes=MAX_HTTP_BYTES,
        )
        _validate_bul_json_bytes(raw, allow_empty_as_not_found=allow_empty_as_not_found)
        return raw

    async def _fetch_json_cached(
        self,
        cache_key: str,
        url: str,
    ) -> tuple[Any, bool, float]:
        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            cache_key,
            BUL_TTL_SECONDS,
            lambda: self._fetch_validated_json_bytes(url, allow_empty_as_not_found=False),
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
        if region_id is None:
            return None

        cached_cities = await asyncio.to_thread(
            self._cache.get,
            f"bul_region_{region_id}_cities.json",
            BUL_TTL_SECONDS,
        )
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
        if region_id is None:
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
        url = BUL_CITY_URL.format(city_id=city_id)
        try:
            raw, is_stale, stale_age = await self._cache.get_or_fetch(
                f"bul_city_{city_id}.json",
                BUL_TTL_SECONDS,
                lambda: self._fetch_validated_json_bytes(
                    url,
                    allow_empty_as_not_found=True,
                ),
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None, False, 0.0
            raise
        except _EmptyBulCityBodyError:
            # BUL API returns HTTP 200 with an empty body for unknown/reformed city IDs
            # (and no valid stale cache entry existed to fall back to)
            return None, False, 0.0
        payload = _validate_bul_json_bytes(raw)
        return _extract_city_properties(payload), is_stale, stale_age

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> BulMunicipalStats:
        """Fetch municipal BUL white-area work progress (never queries civic address-info)."""
        primary_id = municipality.pro_com_unpadded
        cached_alias = self._resolved_city_ids.get(municipality.codice_istat)
        resolved_id = cached_alias or primary_id
        caveats: list[str] = []

        try:
            props: dict[str, Any] | None = None
            if cached_alias is not None and cached_alias != primary_id:
                props, is_stale, stale_age = await self._fetch_city_payload(cached_alias)
                if is_stale:
                    caveats.append(
                        f"BUL municipal data served from stale cache (age: {int(stale_age)}s)."
                    )
                if props is not None:
                    caveats.append(
                        f"Resolved BUL historic city_id {cached_alias} for "
                        f"{municipality.comune} (ISTAT {municipality.codice_istat}) "
                        "via BUL region directory."
                    )
            else:
                try:
                    props, is_stale, stale_age = await self._fetch_city_payload(primary_id)
                    if is_stale:
                        caveats.append(
                            f"BUL municipal data served from stale cache (age: {int(stale_age)}s)."
                        )
                except Exception as primary_exc:
                    cached_fb_id = await self._resolve_city_id_from_cached_regions(municipality)
                    if cached_fb_id is None or cached_fb_id == primary_id:
                        raise primary_exc
                    props, fb_stale, fb_age = await self._fetch_city_payload(cached_fb_id)
                    if fb_stale:
                        caveats.append(
                            f"BUL municipal data served from stale cache (age: {int(fb_age)}s)."
                        )
                    if props is None:
                        raise primary_exc
                    resolved_id = cached_fb_id
                    self._resolved_city_ids[municipality.codice_istat] = cached_fb_id
                    caveats.append(
                        f"Resolved BUL historic city_id {cached_fb_id} for "
                        f"{municipality.comune} (ISTAT {municipality.codice_istat}) "
                        "via BUL region directory."
                    )

                if props is None:
                    fallback_id, fb_caveats = await self._resolve_city_id_via_regions(municipality)
                    caveats.extend(fb_caveats)
                    if fallback_id is not None and fallback_id != primary_id:
                        props, fb_stale, fb_age = await self._fetch_city_payload(fallback_id)
                        if fb_stale:
                            caveats.append(
                                f"BUL municipal data served from stale cache (age: {int(fb_age)}s)."
                            )
                        if props is not None:
                            resolved_id = fallback_id
                            self._resolved_city_ids[municipality.codice_istat] = fallback_id
                            caveats.append(
                                f"Resolved BUL historic city_id {fallback_id} for "
                                f"{municipality.comune} (ISTAT {municipality.codice_istat}) "
                                "via BUL region directory."
                            )

            if props is None:
                caveats.append(
                    f"Municipality '{municipality.comune}' ({municipality.codice_istat}) "
                    "was not found in Infratel BUL municipal records."
                )
                return BulMunicipalStats(status="not_found", caveats=caveats)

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
