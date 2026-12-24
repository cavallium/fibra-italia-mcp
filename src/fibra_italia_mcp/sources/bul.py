"""Infratel Banda Ultralarga (BUL) municipal white-area adapter (municipal only)."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import BulMunicipalStats, MunicipalityRef
from fibra_italia_mcp.normalization import normalize_text
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, fetch_bytes_limited

logger = logging.getLogger(__name__)

BUL_BASE_URL: str = "https://bandaultralarga.italia.it/wp-json/bul/v1"
BUL_REGIONS_URL: str = f"{BUL_BASE_URL}/regions"
BUL_REGION_CITIES_URL: str = f"{BUL_BASE_URL}/region/{{region_id}}/cities"
BUL_CITY_URL: str = f"{BUL_BASE_URL}/city/{{city_id}}"

BUL_REGIONS_CACHE_KEY: str = "bul_regions.json"
BUL_TTL_SECONDS: float = 24 * 3600.0


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _regions_match(a: str, b: str) -> bool:
    na = normalize_text(a)
    nb = normalize_text(b)
    if not na or not nb:
        return False
    return na == nb or na.startswith(nb) or nb.startswith(na)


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
        return _clean_str(
            pcn.get("status")
            or pcn.get("state")
            or pcn.get("stato")
            or pcn.get("name")
        )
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

    plan = section.get("plan") if isinstance(section.get("plan"), dict) else {}
    actual = section.get("actual") if isinstance(section.get("actual"), dict) else {}

    return {
        "status": _clean_str(
            section.get("status") or section.get("state") or section.get("stato")
        ),
        "plan_start": _clean_str(
            section.get("plan_start")
            or section.get("planned_start")
            or section.get("scheduled_start")
            or section.get("start_plan")
            or plan.get("start")
        ),
        "plan_end": _clean_str(
            section.get("plan_end")
            or section.get("planned_end")
            or section.get("scheduled_end")
            or section.get("end_plan")
            or plan.get("end")
        ),
        "actual_start": _clean_str(
            section.get("actual_start")
            or section.get("real_start")
            or section.get("start_work")
            or section.get("start_date")
            or actual.get("start")
        ),
        "actual_end": _clean_str(
            section.get("actual_end")
            or section.get("real_end")
            or section.get("end_work")
            or section.get("end_date")
            or actual.get("end")
        ),
        "operability_date": _clean_str(
            section.get("operability_date")
            or section.get("operability")
            or section.get("data_collaudo")
        ),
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
        raise ValueError(
            f"Expected JSON object or array from BUL API, got {type(payload).__name__}"
        )
    return payload


class BulClient:
    """Municipal-only client for Infratel BUL white-area work progress."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache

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

        region_id: str | None = None
        regions = _extract_list_items(regions_payload)
        for reg in regions:
            reg_name = _clean_str(
                reg.get("name")
                or reg.get("region_name")
                or reg.get("nome")
                or reg.get("denominazione")
            )
            reg_id_val = reg.get("id") or reg.get("region_id") or reg.get("cod_reg")
            if reg_name and reg_id_val is not None and _regions_match(
                reg_name, municipality.regione
            ):
                region_id = str(reg_id_val).strip()
                break

        if region_id is None and municipality.codice_regione.isdigit():
            target_reg_int = str(int(municipality.codice_regione))
            for reg in regions:
                reg_id_val = reg.get("id") or reg.get("region_id") or reg.get("cod_reg")
                if reg_id_val is not None and str(reg_id_val).strip() == target_reg_int:
                    region_id = target_reg_int
                    break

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

        target_name = normalize_text(municipality.comune)
        for city in _extract_list_items(cities_payload):
            city_name = _clean_str(
                city.get("name")
                or city.get("city_name")
                or city.get("comune")
                or city.get("nome")
            )
            cid = city.get("city_id") or city.get("id") or city.get("pro_com")
            if city_name and cid is not None and normalize_text(city_name) == target_name:
                return str(cid).strip(), caveats

        return None, caveats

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
        resolved_id = primary_id
        caveats: list[str] = []

        try:
            props, is_stale, stale_age = await self._fetch_city_payload(primary_id)
            if is_stale:
                caveats.append(
                    f"BUL municipal data served from stale cache (age: {int(stale_age)}s)."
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
                        caveats.append(
                            f"Resolved BUL historic city_id {fallback_id} for "
                            f"{municipality.comune} (ISTAT {municipality.codice_istat}) "
                            "via BUL region directory."
                        )
        except Exception as exc:
            logger.warning("BUL municipal fetch failed (%s)", type(exc).__name__)
            return BulMunicipalStats(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        if props is None:
            caveats.append(
                f"Municipality '{municipality.comune}' ({municipality.codice_istat}) "
                "was not found in Infratel BUL municipal records."
            )
            return BulMunicipalStats(status="not_found", caveats=caveats)

        work_progress = props.get("work_progress") or {}
        fiber = _extract_work_dates(work_progress.get("fiber"))
        wireless = _extract_work_dates(work_progress.get("wireless"))
        pcn_status = _extract_pcn_status(props.get("pcn"))

        details: dict[str, Any] = {}
        if "people_data" in props:
            details["people_data"] = props["people_data"]
        if isinstance(work_progress.get("fiber"), dict) and "all_status" in work_progress["fiber"]:
            details["fiber_all_status"] = work_progress["fiber"]["all_status"]
        if (
            isinstance(work_progress.get("wireless"), dict)
            and "all_status" in work_progress["wireless"]
        ):
            details["wireless_all_status"] = work_progress["wireless"]["all_status"]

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


__all__ = [
    "BUL_BASE_URL",
    "BUL_CITY_URL",
    "BUL_REGIONS_CACHE_KEY",
    "BUL_REGIONS_URL",
    "BUL_REGION_CITIES_URL",
    "BUL_TTL_SECONDS",
    "BulClient",
]
