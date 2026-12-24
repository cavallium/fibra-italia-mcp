"""Aruba Connectivity live commercial civic-address coverage adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx

from fibra_italia_mcp.cache import TTLLRUCache
from fibra_italia_mcp.models import CivicSourceResult, MunicipalityRef
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    CivicKey,
    normalize_civico,
    normalize_street,
    normalize_text,
    street_match_score,
)
from fibra_italia_mcp.sources import (
    MAX_HTTP_BYTES,
    create_isolated_session_client,
    fetch_bytes_limited,
    get_aruba_semaphore,
)

logger = logging.getLogger(__name__)

ARUBA_BASE_URL: str = "https://cart.aruba.it"
ARUBA_INIT_URL: str = f"{ARUBA_BASE_URL}/Connectivity"
ARUBA_API_BASE: str = f"{ARUBA_BASE_URL}/Api/Connectivity/Data"

_INIT_HEADERS: dict[str, str] = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_API_HEADERS: dict[str, str] = {
    "Referer": ARUBA_INIT_URL,
    "Origin": ARUBA_BASE_URL,
    "Accept": "application/json, text/plain, */*",
}
_POST_HEADERS: dict[str, str] = {
    **_API_HEADERS,
    "Content-Type": "application/json;charset=UTF-8",
}

_PROV_SIGLA_RE = re.compile(r"\(([A-Za-z]{2})\)")
_TRAILING_PROV_RE = re.compile(r"\s*\([A-Za-z]{2}\)\s*$")
_CANONICAL_DUGS: tuple[str, ...] = (
    "strada statale",
    "strada provinciale",
    "piazzale",
    "piazzetta",
    "piazza",
    "viale",
    "via",
    "corso",
    "largo",
    "localita",
    "frazione",
    "contrada",
    "borgo",
    "strada",
    "vicolo",
    "salita",
    "traversa",
    "lungomare",
)

_PROVIDER_WHOLESALER_MAP: dict[str, str] = {
    "OF": "Open Fiber",
    "FW": "FiberCop",
}
_XGSPON_10G_ADDON_CODE = "FIBER_ADDON_DOWNLOAD10G_UP2500"

ClientFactory = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]
ArubaCacheKey = tuple[str, str, CivicKey]


def _extract_province_sigla(display_name: str) -> str | None:
    matches = _PROV_SIGLA_RE.findall(display_name)
    if not matches:
        return None
    return matches[-1].upper()


def _strip_dug_tokens(norm_street: str) -> tuple[str, set[str]]:
    for dug in _CANONICAL_DUGS:
        if norm_street == dug:
            return dug, set()
        if norm_street.startswith(f"{dug} "):
            remainder = norm_street[len(dug) + 1 :].strip()
            return dug, set(remainder.split())
    return "", set(norm_street.split())


def _select_city(
    candidates: list[dict[str, Any]],
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    target_name = normalize_text(municipality.comune)
    target_sigla = municipality.sigla_provincia.strip().upper()
    is_sardegna = normalize_text(municipality.regione) == "sardegna"

    sardegna_matches: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        city_code = item.get("CityCode")
        if city_code is None or str(city_code).strip() == "":
            continue

        display = str(item.get("CityNameDisplay") or "").strip()
        raw_name = str(item.get("CityName") or "").strip()
        if not raw_name and display:
            raw_name = _TRAILING_PROV_RE.sub("", display).strip()
        if not raw_name:
            continue

        norm_name = normalize_text(raw_name)
        if norm_name != target_name:
            continue

        sigla = _extract_province_sigla(display)
        if sigla == target_sigla:
            return item

        if is_sardegna and sigla in SARDEGNA_PROV_SIGLE:
            sardegna_matches.append(item)

    if len(sardegna_matches) == 1:
        return sardegna_matches[0]
    return None


def _select_address(
    candidates: list[dict[str, Any]],
    street: str,
) -> dict[str, Any] | None:
    target_norm = normalize_street(street)
    if not target_norm:
        return None
    target_dug, _ = _strip_dug_tokens(target_norm)

    scored: list[tuple[float, int, int, dict[str, Any]]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        addr_code = item.get("AddressCode")
        descriptor = item.get("Descriptor")
        addr_name = str(item.get("AddressName") or "").strip()
        if not addr_code or not descriptor or not addr_name:
            continue

        cand_norm = normalize_street(addr_name)
        if cand_norm == target_norm:
            return item

        score = street_match_score(street, addr_name)
        if score < 0.75:
            continue
        cand_dug, _ = _strip_dug_tokens(cand_norm)
        dug_match = 1 if (target_dug and target_dug == cand_dug) else 0
        len_penalty = -abs(len(cand_norm.split()) - len(target_norm.split()))
        scored.append((score, dug_match, len_penalty, item))

    if not scored:
        return None
    scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return scored[0][3]


def _select_house_number(
    candidates: list[dict[str, Any]],
    target_key: CivicKey,
) -> dict[str, Any] | None:
    matches: list[tuple[int, int, dict[str, Any]]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        descriptor = item.get("Descriptor")
        raw_name = str(item.get("HouseNumberName") or "").strip()
        if not descriptor or not raw_name:
            continue
        try:
            cand_key = normalize_civico(raw_name)
        except ValueError:
            continue
        if cand_key != target_key:
            continue
        exact_rank = 1 if bool(item.get("IsExactMatch")) else 0
        real_rank = 1 if bool(item.get("IsRealAddress", True)) else 0
        matches.append((exact_rank, real_rank, item))

    if not matches:
        return None
    matches.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return matches[0][2]


def _to_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        raw_val = value.get("Value") if "Value" in value else value.get("value")
        raw_unit = str(value.get("Unit") or value.get("unit") or "").strip().lower()
        base = _to_positive_float(raw_val)
        if base is None:
            return None
        if raw_unit in {"gbps", "gbit/s", "gbit", "g"}:
            return round(base * 1000.0, 2)
        if raw_unit in {"kbps", "kbit/s", "kbit", "k"}:
            return round(base / 1000.0, 4)
        return base
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if fval > 0 else None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", ".")
        if not cleaned:
            return None
        try:
            fval = float(cleaned)
        except ValueError:
            return None
        return fval if fval > 0 else None
    return None


def _extract_addon_codes(*containers: Any) -> set[str]:
    codes: set[str] = set()
    for container in containers:
        if not isinstance(container, dict):
            continue
        raw_addons = container.get("AvailableAddons")
        if not isinstance(raw_addons, list):
            continue
        for entry in raw_addons:
            if isinstance(entry, str) and entry.strip():
                codes.add(entry.strip().upper())
            elif isinstance(entry, dict):
                for key in ("Code", "ProductCode", "AddonCode", "code"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        codes.add(val.strip().upper())
                        break
    return codes


def _parse_json_bytes(payload: bytes, step_name: str) -> Any:
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON returned by Aruba {step_name}") from exc


def _not_found_result(caveat: str) -> CivicSourceResult:
    return CivicSourceResult(
        source="aruba_live",
        source_kind="live_commercial",
        status="not_found",
        ftth_status="unknown",
        best_technology="UNKNOWN",
        caveats=[caveat],
    )


def _error_result(error_msg: str) -> CivicSourceResult:
    return CivicSourceResult(
        source="aruba_live",
        source_kind="live_commercial",
        status="error",
        ftth_status="unknown",
        best_technology="UNKNOWN",
        error=error_msg,
    )


class ArubaClient:
    """Isolated-session client for the 5-step Aruba Connectivity civic lookup."""

    def __init__(
        self,
        civic_cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] | None = None,
        semaphore: asyncio.Semaphore | None = None,
        timeout: float = 15.0,
        client_factory: ClientFactory = create_isolated_session_client,
    ) -> None:
        self._civic_cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = (
            civic_cache if civic_cache is not None else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
        )
        self._semaphore = semaphore
        self.timeout = timeout
        self._client_factory = client_factory

    async def check_address(
        self,
        municipality: MunicipalityRef,
        street: str,
        civico: str,
        *,
        civic_key: CivicKey | None = None,
    ) -> CivicSourceResult:
        """Check live commercial FTTH/FTTC sellability at an exact Italian civic address."""
        try:
            target_civic_key = civic_key if civic_key is not None else normalize_civico(civico)
        except ValueError as exc:
            return _error_result(f"Invalid civic number: {exc}")

        cache_key: ArubaCacheKey = (
            municipality.codice_istat,
            normalize_street(street),
            target_civic_key,
        )
        cached = self._civic_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _execute() -> CivicSourceResult:
            sem = self._semaphore if self._semaphore is not None else get_aruba_semaphore()
            async with sem, self._client_factory(timeout=self.timeout) as client:
                return await self._lookup_with_client(
                    client=client,
                    municipality=municipality,
                    street=street,
                    civico=civico,
                    target_civic_key=target_civic_key,
                )

        try:
            result = await asyncio.wait_for(_execute(), timeout=self.timeout)
        except (TimeoutError, asyncio.TimeoutError):
            self._log_error(municipality, "timeout", f"timed out after {self.timeout:.1f}s")
            return _error_result(f"Aruba lookup timed out after {self.timeout:.1f}s")
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            self._log_error(municipality, "http_status", f"HTTP {status_code}")
            return _error_result(f"Aruba HTTP error {status_code}")
        except httpx.TimeoutException as exc:
            self._log_error(municipality, "http_timeout", type(exc).__name__)
            return _error_result(f"Aruba request timed out ({type(exc).__name__})")
        except Exception as exc:
            self._log_error(municipality, type(exc).__name__, str(exc))
            return _error_result(f"Aruba lookup failed: {type(exc).__name__}: {exc}")

        self._civic_cache.set_if_cacheable(cache_key, result)
        return result

    def _log_error(
        self,
        municipality: MunicipalityRef,
        category: str,
        detail: str,
    ) -> None:
        debug_enabled = os.environ.get("FIBRA_ITALIA_DEBUG", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if debug_enabled:
            logger.warning(
                "Aruba lookup error for ISTAT %s (%s): %s [%s]",
                municipality.codice_istat,
                municipality.comune,
                category,
                detail,
            )
        else:
            logger.warning(
                "Aruba lookup error for ISTAT %s: %s",
                municipality.codice_istat,
                category,
            )

    async def _lookup_with_client(
        self,
        *,
        client: httpx.AsyncClient,
        municipality: MunicipalityRef,
        street: str,
        civico: str,
        target_civic_key: CivicKey,
    ) -> CivicSourceResult:
        # Step 1: Initialize isolated session cookies
        await fetch_bytes_limited(
            client,
            "GET",
            ARUBA_INIT_URL,
            max_bytes=MAX_HTTP_BYTES,
            headers=_INIT_HEADERS,
        )

        # Step 2: Resolve municipality in Aruba catalog
        cities_raw = await fetch_bytes_limited(
            client,
            "GET",
            f"{ARUBA_API_BASE}/GetCities",
            max_bytes=MAX_HTTP_BYTES,
            params={"term": municipality.comune},
            headers=_API_HEADERS,
        )
        cities_data = _parse_json_bytes(cities_raw, "GetCities")
        if not isinstance(cities_data, list):
            raise ValueError("Expected list from Aruba GetCities")

        selected_city = _select_city(cities_data, municipality)
        if selected_city is None:
            return _not_found_result(
                f"Aruba did not match municipality {municipality.comune} "
                f"({municipality.sigla_provincia})."
            )
        city_code = str(selected_city["CityCode"]).strip()

        # Step 3: Resolve street address
        addresses_raw = await fetch_bytes_limited(
            client,
            "GET",
            f"{ARUBA_API_BASE}/GetAddresses",
            max_bytes=MAX_HTTP_BYTES,
            params={"term": street.strip(), "cityCode": city_code},
            headers=_API_HEADERS,
        )
        addresses_data = _parse_json_bytes(addresses_raw, "GetAddresses")
        if not isinstance(addresses_data, list):
            raise ValueError("Expected list from Aruba GetAddresses")

        selected_addr = _select_address(addresses_data, street)
        if selected_addr is None:
            return _not_found_result("Aruba did not match the requested street in this city.")
        address_code = str(selected_addr["AddressCode"]).strip()

        # Step 4: Resolve exact house number (strict 3-tuple CivicKey match)
        civico_query = civico.strip()
        houses_raw = await fetch_bytes_limited(
            client,
            "GET",
            f"{ARUBA_API_BASE}/GetHouseNumbers",
            max_bytes=MAX_HTTP_BYTES,
            params={"term": civico_query, "addressCode": address_code},
            headers=_API_HEADERS,
        )
        houses_data = _parse_json_bytes(houses_raw, "GetHouseNumbers")
        if not isinstance(houses_data, list):
            raise ValueError("Expected list from Aruba GetHouseNumbers")

        if not houses_data and target_civic_key.base_number != civico_query:
            houses_raw = await fetch_bytes_limited(
                client,
                "GET",
                f"{ARUBA_API_BASE}/GetHouseNumbers",
                max_bytes=MAX_HTTP_BYTES,
                params={"term": target_civic_key.base_number, "addressCode": address_code},
                headers=_API_HEADERS,
            )
            houses_data = _parse_json_bytes(houses_raw, "GetHouseNumbers")
            if not isinstance(houses_data, list):
                raise ValueError("Expected list from Aruba GetHouseNumbers")

        selected_house = _select_house_number(houses_data, target_civic_key)
        if selected_house is None:
            return _not_found_result(
                "Aruba did not find an exact civic number match (base/exponent/color)."
            )

        egon_id_raw = selected_house.get("HouseNumberCode")
        egon_id = str(egon_id_raw).strip() if egon_id_raw is not None else None
        if egon_id == "":
            egon_id = None

        # Step 5a: Check availability at exact street/number descriptor
        avail_raw = await fetch_bytes_limited(
            client,
            "POST",
            f"{ARUBA_API_BASE}/GetAddressNumberAvailability",
            max_bytes=MAX_HTTP_BYTES,
            json={
                "streetDescriptor": selected_addr["Descriptor"],
                "numberDescriptor": selected_house["Descriptor"],
            },
            headers=_POST_HEADERS,
        )
        availability = _parse_json_bytes(avail_raw, "GetAddressNumberAvailability")
        if not isinstance(availability, dict):
            raise ValueError("Expected object from Aruba GetAddressNumberAvailability")

        is_available = bool(availability.get("IsAvailable"))
        if not is_available:
            return CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="unavailable",
                best_technology="NONE",
                wholesalers=[],
                egon_id=egon_id,
                details={
                    "is_available": False,
                    "technology_code": availability.get("TechnologyCode"),
                    "is_on_pianeta_fibra": availability.get("IsOnPianetaFibra"),
                },
            )

        # Step 5b: Fetch commercial catalog details for available address
        activation_data = availability.get("AddressData")
        catalog: dict[str, Any] = {}
        if activation_data:
            catalog_raw = await fetch_bytes_limited(
                client,
                "POST",
                f"{ARUBA_API_BASE}/GetCatalog",
                max_bytes=MAX_HTTP_BYTES,
                json={"ActivationAddressData": activation_data},
                headers=_POST_HEADERS,
            )
            parsed_catalog = _parse_json_bytes(catalog_raw, "GetCatalog")
            if not isinstance(parsed_catalog, dict):
                raise ValueError("Expected object from Aruba GetCatalog")
            catalog = parsed_catalog

        return self._translate_catalog_result(
            availability=availability,
            catalog=catalog,
            egon_id=egon_id,
        )

    def _translate_catalog_result(
        self,
        *,
        availability: dict[str, Any],
        catalog: dict[str, Any],
        egon_id: str | None,
    ) -> CivicSourceResult:
        plan_configs = catalog.get("PlanConfigurations")
        first_plan: dict[str, Any] = (
            plan_configs[0]
            if isinstance(plan_configs, list)
            and plan_configs
            and isinstance(plan_configs[0], dict)
            else {}
        )
        fiber_service: dict[str, Any] = (
            first_plan.get("FiberService")
            if isinstance(first_plan.get("FiberService"), dict)
            else {}
        )
        speed_spec: dict[str, Any] = (
            fiber_service.get("SpeedSpecification")
            if isinstance(fiber_service.get("SpeedSpecification"), dict)
            else {}
        )

        addon_codes = _extract_addon_codes(catalog, first_plan, fiber_service)
        raw_tech = str(
            fiber_service.get("TechnologyCode") or availability.get("TechnologyCode") or ""
        ).strip().upper()
        provider_code = str(fiber_service.get("ProviderCode") or "").strip().upper()

        max_std_down = _to_positive_float(speed_spec.get("MaxStandardDownload"))
        max_std_up = _to_positive_float(speed_spec.get("MaxStandardUpload"))
        max_opt_down = _to_positive_float(speed_spec.get("MaxOptionalDownload"))
        max_opt_up = _to_positive_float(speed_spec.get("MaxOptionalUpload"))
        est_down = _to_positive_float(speed_spec.get("EstimatedDownload"))
        est_up = _to_positive_float(speed_spec.get("EstimatedUpload"))

        details: dict[str, Any] = {
            "provider_code": provider_code or None,
            "technology_code": raw_tech or None,
            "technology_variant_code": fiber_service.get("TechnologyVariantCode"),
            "cluster_technology_variant_code": fiber_service.get("ClusterTechnologyVariantCode"),
            "availability_area_code": fiber_service.get("AvailabilityAreaCode"),
            "is_on_pianeta_fibra": availability.get("IsOnPianetaFibra"),
            "standard_download_mbps": max_std_down,
            "standard_upload_mbps": max_std_up,
            "optional_download_mbps": max_opt_down,
            "available_addons": sorted(addon_codes),
        }

        caveats: list[str] = []
        if raw_tech == "FTTH":
            wholesalers: list[str] = []
            mapped = _PROVIDER_WHOLESALER_MAP.get(provider_code)
            if mapped:
                wholesalers.append(mapped)
            if provider_code == "FW":
                caveats.append(
                    "Aruba FW FTTH uses FiberCop/Fastweb wholesale transport."
                )

            has_xgspon_10g = (
                (max_opt_down is not None and max_opt_down >= 10000.0)
                or _XGSPON_10G_ADDON_CODE in addon_codes
            )
            if has_xgspon_10g:
                max_down = (
                    max_opt_down
                    if (max_opt_down is not None and max_opt_down >= 10000.0)
                    else 10000.0
                )
                max_up = max_opt_up if max_opt_up is not None else 2500.0
            else:
                max_down = max_std_down
                max_up = max_std_up

            return CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=wholesalers,
                max_download_mbps=max_down,
                max_upload_mbps=max_up,
                egon_id=egon_id,
                caveats=caveats,
                details=details,
            )

        if raw_tech == "FTTC":
            return CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="unavailable",
                best_technology="FTTC",
                wholesalers=[],
                max_download_mbps=max_std_down,
                max_upload_mbps=max_std_up,
                estimated_download_mbps=est_down,
                estimated_upload_mbps=est_up,
                egon_id=egon_id,
                caveats=caveats,
                details=details,
            )

        if raw_tech == "FWA":
            return CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="unavailable",
                best_technology="FWA",
                wholesalers=[],
                max_download_mbps=max_std_down,
                max_upload_mbps=max_std_up,
                estimated_download_mbps=est_down,
                estimated_upload_mbps=est_up,
                egon_id=egon_id,
                caveats=caveats,
                details=details,
            )

        caveats.append(f"Unrecognized commercial technology code: {raw_tech or 'empty'}.")
        return CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="ok",
            ftth_status="unknown",
            best_technology="UNKNOWN",
            wholesalers=[],
            egon_id=egon_id,
            caveats=caveats,
            details=details,
        )


__all__ = [
    "ARUBA_API_BASE",
    "ARUBA_BASE_URL",
    "ARUBA_INIT_URL",
    "ArubaClient",
]
