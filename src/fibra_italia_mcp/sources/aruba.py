"""Aruba Connectivity live commercial civic-address coverage adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

import httpx

from fibra_italia_mcp.cache import TTLLRUCache
from fibra_italia_mcp.models import CivicSourceResult, MunicipalityRef
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    CivicKey,
    extract_dug_and_body,
    generate_street_query_variants,
    is_env_truthy,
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
_ITALIAN_THOUSANDS_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3})+(?:,\d+)?$")

_PROVIDER_WHOLESALER_MAP: dict[str, str] = {
    "OF": "Open Fiber",
    "FW": "FiberCop",
}
_TECH_RANK: dict[str, int] = {
    "FTTH": 3,
    "FTTC": 2,
    "FWA": 1,
}
_XGSPON_10G_ADDON_CODE = "FIBER_ADDON_DOWNLOAD10G_UP2500"

ClientFactory = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]
ArubaCacheKey = tuple[str, str, str, CivicKey]


@dataclass(frozen=True, slots=True)
class _ParsedPlan:
    index: int
    plan: dict[str, Any]
    fiber_service: dict[str, Any]
    raw_tech: str
    tech_rank: int
    provider_code: str
    addon_codes: frozenset[str]
    max_std_down: float | None
    max_std_up: float | None
    max_opt_down: float | None
    max_opt_up: float | None
    est_down: float | None
    est_up: float | None
    eff_down: float | None
    eff_up: float | None


def _extract_province_sigla(display_name: str) -> str | None:
    matches = _PROV_SIGLA_RE.findall(display_name)
    if not matches:
        return None
    return matches[-1].upper()


def _bilingual_name_variants(name: str) -> set[str]:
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


def _select_city(
    candidates: list[dict[str, Any]],
    municipality: MunicipalityRef,
) -> dict[str, Any] | None:
    target_variants = _bilingual_name_variants(municipality.comune)
    if not target_variants:
        return None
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

        cand_variants = _bilingual_name_variants(raw_name)
        if not (target_variants & cand_variants):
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
    target_dug, _ = extract_dug_and_body(street)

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
        cand_dug, _ = extract_dug_and_body(addr_name)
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
        if item.get("IsRealAddress") is False:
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
        real_rank = 1 if item.get("IsRealAddress") is True else 0
        exact_rank = 1 if bool(item.get("IsExactMatch")) else 0
        matches.append((real_rank, exact_rank, item))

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
        if raw_unit in {"gbps", "gbit/s", "gbit", "gb/s", "gb", "g"}:
            scaled = round(base * 1000.0, 2)
            return scaled if math.isfinite(scaled) and scaled > 0 else None
        if raw_unit in {"kbps", "kbit/s", "kbit", "kb/s", "kb", "k"}:
            scaled = round(base / 1000.0, 4)
            return scaled if math.isfinite(scaled) and scaled > 0 else None
        return base
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) and fval > 0 else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if _ITALIAN_THOUSANDS_RE.fullmatch(cleaned):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", ".")
        try:
            fval = float(cleaned)
        except ValueError:
            return None
        return fval if math.isfinite(fval) and fval > 0 else None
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


def _compute_effective_speeds(
    *,
    raw_tech: str,
    addon_codes: set[str] | frozenset[str],
    max_std_down: float | None,
    max_std_up: float | None,
    max_opt_down: float | None,
    max_opt_up: float | None,
) -> tuple[float | None, float | None]:
    if raw_tech == "FTTH" and _XGSPON_10G_ADDON_CODE in addon_codes:
        eff_down: float | None = max(
            max_opt_down or 0.0,
            max_std_down or 0.0,
            10000.0,
        )
        eff_up: float | None = max_opt_up if max_opt_up is not None else 2500.0
        return eff_down, eff_up
    if max_opt_down is not None and max_opt_down > (max_std_down or 0.0):
        return max_opt_down, (max_opt_up if max_opt_up is not None else max_std_up)
    return max_std_down, max_std_up


def _build_street_query_terms(street: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    raw = street.strip()
    for candidate in [raw, *generate_street_query_variants(street)]:
        cleaned = candidate.strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            terms.append(cleaned)
    return terms


def _build_city_query_terms(comune: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    candidates = [comune.strip()]
    if "/" in comune:
        candidates.extend(part.strip() for part in comune.split("/"))
    for candidate in candidates:
        key = candidate.casefold()
        if candidate and key not in seen:
            seen.add(key)
            terms.append(candidate)
    return terms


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
            "aruba",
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
        if is_env_truthy("FIBRA_ITALIA_DEBUG"):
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

        # Step 2: Resolve municipality in Aruba catalog (with bilingual slash-split retry)
        selected_city: dict[str, Any] | None = None
        for city_term in _build_city_query_terms(municipality.comune):
            cities_raw = await fetch_bytes_limited(
                client,
                "GET",
                f"{ARUBA_API_BASE}/GetCities",
                max_bytes=MAX_HTTP_BYTES,
                params={"term": city_term},
                headers=_API_HEADERS,
            )
            cities_data = _parse_json_bytes(cities_raw, "GetCities")
            if not isinstance(cities_data, list):
                raise TypeError("Expected list from Aruba GetCities")
            selected_city = _select_city(cities_data, municipality)
            if selected_city is not None:
                break

        if selected_city is None:
            return _not_found_result(
                f"Aruba did not match municipality {municipality.comune} "
                f"({municipality.sigla_provincia})."
            )
        city_code = str(selected_city["CityCode"]).strip()

        # Step 3: Resolve street address (retrying normalized/preposition/numeral variants)
        selected_addr: dict[str, Any] | None = None
        for street_term in _build_street_query_terms(street):
            addresses_raw = await fetch_bytes_limited(
                client,
                "GET",
                f"{ARUBA_API_BASE}/GetAddresses",
                max_bytes=MAX_HTTP_BYTES,
                params={"term": street_term, "cityCode": city_code},
                headers=_API_HEADERS,
            )
            addresses_data = _parse_json_bytes(addresses_raw, "GetAddresses")
            if not isinstance(addresses_data, list):
                raise TypeError("Expected list from Aruba GetAddresses")
            selected_addr = _select_address(addresses_data, street)
            if selected_addr is not None:
                break

        if selected_addr is None:
            return _not_found_result("Aruba did not match the requested street in this city.")
        address_code = str(selected_addr["AddressCode"]).strip()

        # Step 4: Resolve exact house number (strict 3-tuple CivicKey match, real addresses only)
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
            raise TypeError("Expected list from Aruba GetHouseNumbers")

        selected_house = _select_house_number(houses_data, target_civic_key)
        if selected_house is None and target_civic_key.base_number != civico_query:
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
                raise TypeError("Expected list from Aruba GetHouseNumbers")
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
            raise TypeError("Expected object from Aruba GetAddressNumberAvailability")

        is_available = bool(availability.get("IsAvailable"))
        if not is_available:
            is_on_pianeta_fibra = availability.get("IsOnPianetaFibra") is True
            if is_on_pianeta_fibra:
                return CivicSourceResult(
                    source="aruba_live",
                    source_kind="live_commercial",
                    status="ok",
                    ftth_status="unknown",
                    best_technology="UNKNOWN",
                    wholesalers=[],
                    egon_id=egon_id,
                    caveats=[
                        "Aruba does not sell directly on this circuit and redirects to "
                        "Pianeta Fibra; commercial FTTH availability cannot be ruled out "
                        "from Aruba alone."
                    ],
                    details={
                        "is_available": False,
                        "technology_code": availability.get("TechnologyCode"),
                        "is_on_pianeta_fibra": True,
                        "pianeta_fibra_offer_code": availability.get("PianetaFibraOfferCode"),
                    },
                )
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
                raise TypeError("Expected object from Aruba GetCatalog")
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
        raw_plans = catalog.get("PlanConfigurations")
        plan_dicts: list[dict[str, Any]] = (
            [p for p in raw_plans if isinstance(p, dict)] if isinstance(raw_plans, list) else []
        )
        if not plan_dicts:
            plan_dicts = [{}]

        parsed_plans: list[_ParsedPlan] = []
        for idx, plan in enumerate(plan_dicts):
            raw_fs = plan.get("FiberService")
            fiber_service: dict[str, Any] = raw_fs if isinstance(raw_fs, dict) else {}
            raw_ss = fiber_service.get("SpeedSpecification")
            speed_spec: dict[str, Any] = raw_ss if isinstance(raw_ss, dict) else {}

            raw_tech = (
                str(fiber_service.get("TechnologyCode") or availability.get("TechnologyCode") or "")
                .strip()
                .upper()
            )
            provider_code = str(fiber_service.get("ProviderCode") or "").strip().upper()
            plan_addons = frozenset(_extract_addon_codes(catalog, plan, fiber_service))

            max_std_down = _to_positive_float(speed_spec.get("MaxStandardDownload"))
            max_std_up = _to_positive_float(speed_spec.get("MaxStandardUpload"))
            max_opt_down = _to_positive_float(speed_spec.get("MaxOptionalDownload"))
            max_opt_up = _to_positive_float(speed_spec.get("MaxOptionalUpload"))
            est_down = _to_positive_float(speed_spec.get("EstimatedDownload"))
            est_up = _to_positive_float(speed_spec.get("EstimatedUpload"))

            eff_down, eff_up = _compute_effective_speeds(
                raw_tech=raw_tech,
                addon_codes=plan_addons,
                max_std_down=max_std_down,
                max_std_up=max_std_up,
                max_opt_down=max_opt_down,
                max_opt_up=max_opt_up,
            )

            parsed_plans.append(
                _ParsedPlan(
                    index=idx,
                    plan=plan,
                    fiber_service=fiber_service,
                    raw_tech=raw_tech,
                    tech_rank=_TECH_RANK.get(raw_tech, 0),
                    provider_code=provider_code,
                    addon_codes=plan_addons,
                    max_std_down=max_std_down,
                    max_std_up=max_std_up,
                    max_opt_down=max_opt_down,
                    max_opt_up=max_opt_up,
                    est_down=est_down,
                    est_up=est_up,
                    eff_down=eff_down,
                    eff_up=eff_up,
                )
            )

        best = max(
            parsed_plans,
            key=lambda p: (
                p.tech_rank,
                p.eff_down if p.eff_down is not None else -1.0,
                p.eff_up if p.eff_up is not None else -1.0,
                -p.index,
            ),
        )
        matching_plans = [p for p in parsed_plans if p.raw_tech == best.raw_tech]

        addon_codes: set[str] = _extract_addon_codes(catalog)
        for p in matching_plans:
            addon_codes.update(p.addon_codes)

        fiber_service = best.fiber_service
        raw_tech = best.raw_tech
        provider_code = best.provider_code

        details: dict[str, Any] = {
            "provider_code": provider_code or None,
            "technology_code": raw_tech or None,
            "technology_variant_code": fiber_service.get("TechnologyVariantCode"),
            "cluster_technology_variant_code": fiber_service.get("ClusterTechnologyVariantCode"),
            "availability_area_code": fiber_service.get("AvailabilityAreaCode"),
            "is_on_pianeta_fibra": availability.get("IsOnPianetaFibra"),
            "standard_download_mbps": best.max_std_down,
            "standard_upload_mbps": best.max_std_up,
            "optional_download_mbps": best.max_opt_down,
            "available_addons": sorted(addon_codes),
        }

        caveats: list[str] = []
        if raw_tech == "FTTH":
            wholesalers_set: set[str] = set()
            unknown_providers: set[str] = set()
            has_fw_provider = False
            for p in matching_plans:
                code = p.provider_code
                if not code:
                    continue
                mapped = _PROVIDER_WHOLESALER_MAP.get(code)
                if mapped:
                    wholesalers_set.add(mapped)
                    if code == "FW":
                        has_fw_provider = True
                else:
                    unknown_providers.add(code)

            wholesalers = sorted(wholesalers_set, key=str.casefold)
            if has_fw_provider:
                caveats.append("Aruba FW FTTH uses FiberCop/Fastweb wholesale transport.")
            for code in sorted(unknown_providers):
                caveats.append(
                    f"Unrecognized Aruba FTTH provider code '{code}'; "
                    "wholesale operator could not be mapped."
                )

            max_down, max_up = _compute_effective_speeds(
                raw_tech=raw_tech,
                addon_codes=addon_codes,
                max_std_down=best.max_std_down,
                max_std_up=best.max_std_up,
                max_opt_down=best.max_opt_down,
                max_opt_up=best.max_opt_up,
            )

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
                max_download_mbps=best.eff_down,
                max_upload_mbps=best.eff_up,
                estimated_download_mbps=best.est_down,
                estimated_upload_mbps=best.est_up,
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
                max_download_mbps=best.eff_down,
                max_upload_mbps=best.eff_up,
                estimated_download_mbps=best.est_down,
                estimated_upload_mbps=best.est_up,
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
