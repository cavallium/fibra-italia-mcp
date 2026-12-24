"""FastMCP / MCPServer wiring and service orchestration for fibra-italia-mcp."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import time
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx

try:
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    _fastmcp_mod: Any = importlib.import_module("mcp.server.fastmcp")
    Context = _fastmcp_mod.Context  # type: ignore[misc]
    FastMCP = _fastmcp_mod.FastMCP  # type: ignore[misc]

try:
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover - compatibility with older mcp SDK
    ToolAnnotations = None  # type: ignore[assignment,misc]

from fibra_italia_mcp import __version__
from fibra_italia_mcp.cache import DiskCache, TTLLRUCache
from fibra_italia_mcp.consensus import compute_consensus
from fibra_italia_mcp.models import (
    AddressFiberResponse,
    AgcomMunicipalStats,
    BulMunicipalStats,
    CivicSourceKind,
    CivicSourceName,
    CivicSourceResult,
    ConnettiMunicipalStats,
    DisambiguationCandidate,
    MunicipalityCoverageResponse,
    MunicipalityRef,
    ResponseStatus,
)
from fibra_italia_mcp.normalization import (
    CivicKey,
    is_ascii_digits,
    is_env_truthy,
    normalize_istat_code,
    parse_address_and_civico,
    street_body_tokens,
)
from fibra_italia_mcp.sources import create_stateless_client
from fibra_italia_mcp.sources.agcom import AgcomClient
from fibra_italia_mcp.sources.aruba import ArubaClient
from fibra_italia_mcp.sources.bul import BulClient
from fibra_italia_mcp.sources.connetti import ConnettiClient
from fibra_italia_mcp.sources.istat import IstatRepository

logger = logging.getLogger(__name__)

DEFAULT_CIVIC_TIMEOUT_SECONDS: float = 25.0
DEFAULT_MUNICIPAL_TIMEOUT_SECONDS: float = 30.0
MAX_LOCATION_INPUT_LENGTH: int = 256
MAX_QUALIFIER_INPUT_LENGTH: int = 64

# Verified historic pre-transfer ISTAT codes (Legge 84/2021, Marche -> Emilia-Romagna)
_HISTORIC_CROSS_REGION_CODE_MAP: dict[str, str] = {
    "041033": "099030",  # Montecopiolo (PU, Marche -> RN, Emilia-Romagna)
    "041060": "099031",  # Sassofeltrio (PU, Marche -> RN, Emilia-Romagna)
}

_READ_ONLY_TOOL_ANNOTATIONS: Any = (
    ToolAnnotations.model_validate(
        {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    if ToolAnnotations is not None
    else None
)


def _civic_error_result(
    source: CivicSourceName,
    source_kind: CivicSourceKind,
    error: str,
) -> CivicSourceResult:
    return CivicSourceResult(
        source=source,
        source_kind=source_kind,
        status="error",
        ftth_status="unknown",
        best_technology="UNKNOWN",
        error=error,
    )


def _civic_skipped_result(
    source: CivicSourceName,
    source_kind: CivicSourceKind,
    reason: str,
) -> CivicSourceResult:
    return CivicSourceResult(
        source=source,
        source_kind=source_kind,
        status="skipped",
        ftth_status="unknown",
        best_technology="UNKNOWN",
        caveats=[reason],
    )


def _collect_task_outcome(
    name: str,
    task: asyncio.Task[Any],
) -> tuple[Any, Exception | None]:
    if task.cancelled():
        return None, RuntimeError(f"Task '{name}' was cancelled")
    try:
        return task.result(), None
    except asyncio.CancelledError:
        return None, RuntimeError(f"Task '{name}' was cancelled")
    except Exception as exc:
        return None, exc


def _timeout_error_for_budget(timeout: float) -> TimeoutError:
    if timeout < 0.05:
        return TimeoutError("Timed out (overall lookup budget exhausted)")
    return TimeoutError(f"Timed out after {timeout:.1f}s overall lookup budget")


async def _gather_with_budget(
    coros: dict[str, Coroutine[Any, Any, Any]],
    *,
    timeout: float,
) -> dict[str, tuple[Any, Exception | None]]:
    """Run named coroutines concurrently with an overall budget preserving completed results."""
    if not coros:
        return {}

    if timeout <= 0:
        for coro in coros.values():
            coro.close()
        return {
            name: (None, TimeoutError("Overall lookup budget exhausted before source query"))
            for name in coros
        }

    tasks: dict[str, asyncio.Task[Any]] = {
        name: asyncio.create_task(coro) for name, coro in coros.items()
    }
    task_to_name = {task: name for name, task in tasks.items()}

    try:
        done, pending = await asyncio.wait(tasks.values(), timeout=timeout)
    except BaseException:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        raise

    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    outcomes: dict[str, tuple[Any, Exception | None]] = {
        task_to_name[task]: _collect_task_outcome(task_to_name[task], task) for task in done
    }
    for task in pending:
        outcomes[task_to_name[task]] = (None, _timeout_error_for_budget(timeout))
    return outcomes


@dataclass(frozen=True, slots=True)
class _ValidatedAddress:
    street: str
    civico: str
    civic_key: CivicKey
    unit_info: str | None = None


def _contains_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_address_input(
    comune: str,
    indirizzo: str,
    civico: str | None,
    provincia: str | None,
    query: dict[str, Any],
) -> tuple[_ValidatedAddress | None, AddressFiberResponse | None]:
    if any(
        val is not None and _contains_control_chars(val)
        for val in (comune, indirizzo, civico, provincia)
    ):
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=["Input contains disallowed control characters."],
        )

    if not comune or not comune.strip() or not indirizzo or not indirizzo.strip():
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=["Both 'comune' and 'indirizzo' must be non-empty strings."],
        )

    if len(comune) > MAX_LOCATION_INPUT_LENGTH or len(indirizzo) > MAX_LOCATION_INPUT_LENGTH:
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (
                    f"Parameters 'comune' and 'indirizzo' must be at most "
                    f"{MAX_LOCATION_INPUT_LENGTH} characters."
                )
            ],
        )

    if (civico is not None and len(civico) > MAX_QUALIFIER_INPUT_LENGTH) or (
        provincia is not None and len(provincia) > MAX_QUALIFIER_INPUT_LENGTH
    ):
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (
                    f"Parameters 'civico' and 'provincia' must be at most "
                    f"{MAX_QUALIFIER_INPUT_LENGTH} characters."
                )
            ],
        )

    try:
        parsed = parse_address_and_civico(indirizzo, civico)
    except ValueError as exc:
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (
                    f"Invalid civic number ('civico'): {exc}. "
                    "Provide a valid Italian civic number (e.g., '14', '2/A', '10 rosso', 'snc')."
                )
            ],
        )

    if not parsed.street or not street_body_tokens(parsed.street):
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (
                    "Invalid street name ('indirizzo'): provide a complete street name "
                    "(e.g., 'Via Torino')."
                )
            ],
        )

    if parsed.civic_key is None or not parsed.civico:
        return None, AddressFiberResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (
                    "Missing civic number ('civico'). Provide it via the 'civico' parameter "
                    "or after a comma (e.g., 'Via 20 Settembre, 14')."
                )
            ],
        )

    return (
        _ValidatedAddress(
            street=parsed.street,
            civico=parsed.civico,
            civic_key=parsed.civic_key,
            unit_info=parsed.unit_info,
        ),
        None,
    )


def _validate_municipality_input(
    comune: str,
    provincia: str | None,
    query: dict[str, Any],
) -> MunicipalityCoverageResponse | None:
    if any(val is not None and _contains_control_chars(val) for val in (comune, provincia)):
        return MunicipalityCoverageResponse(
            status="invalid_input",
            query=query,
            caveats=["Input contains disallowed control characters."],
        )

    if not comune or not comune.strip():
        return MunicipalityCoverageResponse(
            status="invalid_input",
            query=query,
            caveats=["Parameter 'comune' must be a non-empty string."],
        )

    if len(comune) > MAX_LOCATION_INPUT_LENGTH:
        return MunicipalityCoverageResponse(
            status="invalid_input",
            query=query,
            caveats=[f"Parameter 'comune' must be at most {MAX_LOCATION_INPUT_LENGTH} characters."],
        )

    if provincia is not None and len(provincia) > MAX_QUALIFIER_INPUT_LENGTH:
        return MunicipalityCoverageResponse(
            status="invalid_input",
            query=query,
            caveats=[
                (f"Parameter 'provincia' must be at most {MAX_QUALIFIER_INPUT_LENGTH} characters.")
            ],
        )
    return None


def _unwrap_civic_outcome(
    outcomes: dict[str, tuple[Any, Exception | None]],
    key: str,
    source: CivicSourceName,
    source_kind: CivicSourceKind,
    log_label: str,
) -> CivicSourceResult:
    val, err = outcomes[key]
    if err is not None:
        logger.warning("%s failed (%s)", log_label, type(err).__name__)
        return _civic_error_result(source, source_kind, f"{type(err).__name__}: {err}")
    return val


def _unwrap_municipal_outcomes(
    outcomes: dict[str, tuple[Any, Exception | None]],
    include_bul_details: bool,
) -> tuple[AgcomMunicipalStats, ConnettiMunicipalStats, BulMunicipalStats]:
    agcom_val, agcom_err = outcomes["agcom"]
    if agcom_err is not None:
        logger.warning("AGCOM municipal stats failed (%s)", type(agcom_err).__name__)
        agcom_stats = AgcomMunicipalStats(
            status="error",
            error=f"{type(agcom_err).__name__}: {agcom_err}",
        )
    else:
        agcom_stats = agcom_val

    connetti_val, connetti_err = outcomes["connetti"]
    if connetti_err is not None:
        logger.warning("Connetti municipal stats failed (%s)", type(connetti_err).__name__)
        connetti_stats = ConnettiMunicipalStats(
            status="error",
            error=f"{type(connetti_err).__name__}: {connetti_err}",
        )
    else:
        connetti_stats = connetti_val[0]

    if include_bul_details:
        bul_val, bul_err = outcomes["bul"]
        if bul_err is not None:
            logger.warning("BUL municipal stats failed (%s)", type(bul_err).__name__)
            bul_stats = BulMunicipalStats(
                status="error",
                error=f"{type(bul_err).__name__}: {bul_err}",
            )
        else:
            bul_stats = bul_val
    else:
        bul_stats = BulMunicipalStats(
            status="skipped",
            caveats=["Skipped because include_bul_details=False."],
        )

    return agcom_stats, connetti_stats, bul_stats


class FibraItaliaService:
    """Dependency-injectable orchestrator for Italian civic & municipal fiber coverage."""

    def __init__(
        self,
        *,
        disk_cache: DiskCache | None = None,
        civic_cache: TTLLRUCache[Any, Any] | None = None,
        agcom_civic_cache: TTLLRUCache[Any, Any] | None = None,
        aruba_civic_cache: TTLLRUCache[Any, Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        istat: IstatRepository | None = None,
        agcom: AgcomClient | None = None,
        connetti: ConnettiClient | None = None,
        bul: BulClient | None = None,
        aruba: ArubaClient | None = None,
        institutional_only: bool | None = None,
        civic_timeout_seconds: float = DEFAULT_CIVIC_TIMEOUT_SECONDS,
        municipal_timeout_seconds: float = DEFAULT_MUNICIPAL_TIMEOUT_SECONDS,
    ) -> None:
        self.disk_cache: DiskCache = disk_cache if disk_cache is not None else DiskCache()
        self.agcom_civic_cache: TTLLRUCache[Any, Any] = (
            agcom_civic_cache
            if agcom_civic_cache is not None
            else (
                civic_cache
                if civic_cache is not None
                else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
            )
        )
        self.aruba_civic_cache: TTLLRUCache[Any, Any] = (
            aruba_civic_cache
            if aruba_civic_cache is not None
            else (
                civic_cache
                if civic_cache is not None
                else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
            )
        )
        self.civic_cache: TTLLRUCache[Any, Any] = (
            civic_cache if civic_cache is not None else self.agcom_civic_cache
        )
        self._owns_http_client: bool = http_client is None
        self.http_client: httpx.AsyncClient = (
            http_client if http_client is not None else create_stateless_client()
        )
        self.istat: IstatRepository = (
            istat if istat is not None else IstatRepository(self.http_client, self.disk_cache)
        )
        self.agcom: AgcomClient = (
            agcom
            if agcom is not None
            else AgcomClient(self.http_client, self.disk_cache, civic_cache=self.agcom_civic_cache)
        )
        self.connetti: ConnettiClient = (
            connetti if connetti is not None else ConnettiClient(self.http_client, self.disk_cache)
        )
        self.bul: BulClient = (
            bul if bul is not None else BulClient(self.http_client, self.disk_cache)
        )
        self.aruba: ArubaClient = (
            aruba if aruba is not None else ArubaClient(civic_cache=self.aruba_civic_cache)
        )
        self.institutional_only: bool = (
            is_env_truthy("FIBRA_ITALIA_INSTITUTIONAL_ONLY")
            if institutional_only is None
            else institutional_only
        )
        self.civic_timeout_seconds: float = civic_timeout_seconds
        self.municipal_timeout_seconds: float = municipal_timeout_seconds

    async def aclose(self) -> None:
        """Close owned HTTP resources cleanly."""
        if self._owns_http_client and not self.http_client.is_closed:
            await self.http_client.aclose()

    async def _resolve_transferred_istat_code(
        self,
        hist_padded: str,
        target_code: str,
        caveats: list[str],
    ) -> MunicipalityRef | None:
        try:
            mapped, _, resolve_caveats = await self.istat.resolve_municipality(target_code)
        except Exception as exc:
            logger.warning(
                "ISTAT lookup failed during historic cross-region fallback (%s)",
                type(exc).__name__,
            )
            return None
        if mapped is None:
            return None

        for caveat in resolve_caveats:
            if caveat not in caveats:
                caveats.append(caveat)
        caveats.append(
            f"Translated historic ISTAT code '{hist_padded}' (pre-transfer, Legge 84/2021) "
            f"to current ISTAT code '{mapped.codice_istat}' ({mapped.comune}, "
            f"{mapped.sigla_provincia})."
        )
        return mapped

    async def _resolve_historic_code(
        self,
        raw: str,
        caveats: list[str],
    ) -> MunicipalityRef | None:
        if not (is_ascii_digits(raw) and 4 <= len(raw) <= 6):
            return None
        hist_padded = normalize_istat_code(raw)
        target_code = _HISTORIC_CROSS_REGION_CODE_MAP.get(hist_padded)
        if target_code is not None:
            return await self._resolve_transferred_istat_code(hist_padded, target_code, caveats)

        try:
            historic = await self.connetti.resolve_historic_code(raw)
        except Exception as exc:
            logger.warning("Connetti historic code fallback failed (%s)", type(exc).__name__)
            return None
        if historic is None:
            return None

        hist_name, hist_region = historic
        try:
            mapped = await self.istat.resolve_by_name_and_region(hist_name, hist_region)
        except Exception as exc:
            logger.warning(
                "ISTAT name+region lookup failed during historic fallback (%s)",
                type(exc).__name__,
            )
            return None
        if mapped is None:
            return None

        caveats.append(
            f"Translated historic pre-2026 ISTAT code '{hist_padded}' to 2026 "
            f"ISTAT code '{mapped.codice_istat}' ({mapped.comune}, {mapped.sigla_provincia})."
        )
        return mapped

    async def _resolve_municipality(
        self,
        comune: str,
        provincia: str | None = None,
    ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate], list[str], str | None]:
        """Resolve municipality via ISTAT with historic ISTAT code fallback.

        Returns (municipality, candidates, caveats, error).
        """
        raw = comune.strip()
        try:
            ref, candidates, caveats = await self.istat.resolve_municipality(raw, provincia)
        except Exception as exc:
            logger.warning("ISTAT municipality resolution failed (%s)", type(exc).__name__)
            return None, [], [], f"{type(exc).__name__}: {exc}"

        caveats = list(caveats)
        if ref is not None:
            return ref, [], caveats, None
        if candidates:
            return None, candidates, caveats, None

        mapped = await self._resolve_historic_code(raw, caveats)
        if mapped is not None:
            return mapped, [], caveats, None

        not_found_caveat = (
            f"Municipality '{raw}' was not found in ISTAT anagrafica. "
            "If this is a frazione or locality, pass the parent administrative comune name."
        )
        if not any(
            "was not found in istat" in c.lower() or "matched provincia" in c.lower()
            for c in caveats
        ):
            caveats.append(not_found_caveat)
        return None, [], caveats, None

    async def _resolve_municipality_with_deadline(
        self,
        comune: str,
        provincia: str | None,
        *,
        deadline: float,
        total_timeout: float,
    ) -> tuple[
        MunicipalityRef | None,
        list[DisambiguationCandidate],
        list[str],
        str | None,
    ]:
        try:
            return await asyncio.wait_for(
                self._resolve_municipality(comune, provincia),
                timeout=max(0.0, deadline - time.monotonic()),
            )
        except (TimeoutError, asyncio.TimeoutError):
            return (
                None,
                [],
                [
                    (
                        f"Municipality resolution timed out after "
                        f"{total_timeout:.1f}s overall lookup budget."
                    )
                ],
                "timeout",
            )

    async def check_address_fiber(
        self,
        comune: str,
        indirizzo: str,
        civico: str | None = None,
        provincia: str | None = None,
        include_live_check: bool = True,
    ) -> AddressFiberResponse:
        """Check civic-address fiber availability across live commercial + institutional sources."""
        query: dict[str, Any] = {
            "comune": comune,
            "indirizzo": indirizzo,
            "civico": civico,
            "provincia": provincia,
            "include_live_check": include_live_check,
        }
        parsed, invalid_resp = _validate_address_input(comune, indirizzo, civico, provincia, query)
        if invalid_resp is not None:
            return invalid_resp
        if parsed is None:
            raise RuntimeError("Address validation returned neither parsed address nor error")

        query["parsed_street"] = parsed.street
        query["parsed_civico"] = parsed.civico
        if parsed.unit_info:
            query["unit_info"] = parsed.unit_info

        if is_env_truthy("FIBRA_ITALIA_DEBUG"):
            logger.debug(
                "check_address_fiber query comune=%r street=%r civico=%r",
                comune,
                parsed.street,
                parsed.civico,
            )

        deadline = time.monotonic() + self.civic_timeout_seconds
        (
            municipality,
            candidates,
            caveats,
            resolve_error,
        ) = await self._resolve_municipality_with_deadline(
            comune,
            provincia,
            deadline=deadline,
            total_timeout=self.civic_timeout_seconds,
        )
        early = self._address_resolution_early_response(
            query=query,
            municipality=municipality,
            candidates=candidates,
            caveats=caveats,
            resolve_error=resolve_error,
        )
        if early is not None:
            return early
        if municipality is None:
            raise RuntimeError("Municipality resolution returned neither municipality nor error")

        if parsed.unit_info:
            caveats.append(
                f"Internal unit qualifier '{parsed.unit_info}' was stripped for civic matching."
            )

        sources = await self._run_civic_sources(
            municipality=municipality,
            parsed=parsed,
            include_live_check=include_live_check,
            deadline=deadline,
            caveats=caveats,
        )
        enabled_sources = [src for src in sources.values() if src.status != "skipped"]
        top_status: ResponseStatus = (
            "error"
            if enabled_sources and all(src.status == "error" for src in enabled_sources)
            else "ok"
        )
        verdict = compute_consensus(
            sources["aruba_live"],
            sources["agcom_visura_20m"],
            sources["connetti_pnrr_1g"],
        )
        return AddressFiberResponse(
            status=top_status,
            query=query,
            municipality=municipality,
            verdict=verdict,
            sources=sources,
            caveats=caveats,
        )

    @staticmethod
    def _address_resolution_early_response(
        *,
        query: dict[str, Any],
        municipality: MunicipalityRef | None,
        candidates: list[DisambiguationCandidate],
        caveats: list[str],
        resolve_error: str | None,
    ) -> AddressFiberResponse | None:
        if resolve_error == "timeout":
            return AddressFiberResponse(status="error", query=query, caveats=caveats)
        if resolve_error is not None:
            return AddressFiberResponse(
                status="error",
                query=query,
                caveats=[f"Failed to load ISTAT municipality dataset: {resolve_error}"],
            )
        if candidates:
            return AddressFiberResponse(
                status="ambiguous",
                query=query,
                disambiguation_candidates=candidates,
                caveats=[
                    *caveats,
                    "Multiple municipalities matched; specify 'provincia' or a 6-digit ISTAT code.",
                ],
            )
        if municipality is None:
            return AddressFiberResponse(status="not_found", query=query, caveats=caveats)
        return None

    async def _run_civic_sources(
        self,
        *,
        municipality: MunicipalityRef,
        parsed: _ValidatedAddress,
        include_live_check: bool,
        deadline: float,
        caveats: list[str],
    ) -> dict[str, CivicSourceResult]:
        effective_live = include_live_check and not self.institutional_only
        coros: dict[str, Coroutine[Any, Any, Any]] = {
            "agcom_visura_20m": self.agcom.check_address(
                municipality,
                parsed.street,
                parsed.civic_key,
            ),
            "connetti_pnrr_1g": self.connetti.check_address(
                municipality,
                parsed.street,
                parsed.civic_key,
            ),
        }
        skipped_live_reason: str | None = None
        if effective_live:
            coros["aruba_live"] = self.aruba.check_address(
                municipality,
                parsed.street,
                parsed.civico,
                civic_key=parsed.civic_key,
            )
        elif self.institutional_only:
            skipped_live_reason = "Disabled by FIBRA_ITALIA_INSTITUTIONAL_ONLY environment setting."
            caveats.append(skipped_live_reason)
        else:
            skipped_live_reason = "Skipped because include_live_check=False."

        remaining_budget = max(0.0, deadline - time.monotonic())
        outcomes = await _gather_with_budget(coros, timeout=remaining_budget)

        if skipped_live_reason is None:
            live_result = _unwrap_civic_outcome(
                outcomes, "aruba_live", "aruba_live", "live_commercial", "Aruba live check"
            )
        else:
            live_result = _civic_skipped_result(
                "aruba_live", "live_commercial", skipped_live_reason
            )

        grid_result = _unwrap_civic_outcome(
            outcomes,
            "agcom_visura_20m",
            "agcom_visura_20m",
            "institutional_grid_20m",
            "AGCOM Visura check",
        )
        pnrr_result = _unwrap_civic_outcome(
            outcomes,
            "connetti_pnrr_1g",
            "connetti_pnrr_1g",
            "pnrr_plan",
            "Connetti PNRR civic check",
        )
        return {
            "aruba_live": live_result,
            "agcom_visura_20m": grid_result,
            "connetti_pnrr_1g": pnrr_result,
        }

    async def get_municipality_coverage(
        self,
        comune: str,
        provincia: str | None = None,
        include_bul_details: bool = True,
    ) -> MunicipalityCoverageResponse:
        """Fetch municipal fiber coverage stats from AGCOM, Connetti PNRR 1G, and BUL."""
        query: dict[str, Any] = {
            "comune": comune,
            "provincia": provincia,
            "include_bul_details": include_bul_details,
        }
        invalid_resp = _validate_municipality_input(comune, provincia, query)
        if invalid_resp is not None:
            return invalid_resp

        deadline = time.monotonic() + self.municipal_timeout_seconds
        (
            municipality,
            candidates,
            caveats,
            resolve_error,
        ) = await self._resolve_municipality_with_deadline(
            comune,
            provincia,
            deadline=deadline,
            total_timeout=self.municipal_timeout_seconds,
        )
        early = self._municipality_resolution_early_response(
            query=query,
            municipality=municipality,
            candidates=candidates,
            caveats=caveats,
            resolve_error=resolve_error,
        )
        if early is not None:
            return early
        if municipality is None:
            raise RuntimeError("Municipality resolution returned neither municipality nor error")

        coros: dict[str, Coroutine[Any, Any, Any]] = {
            "agcom": self.agcom.get_municipality_stats(municipality),
            "connetti": self.connetti.get_municipality_stats(municipality),
        }
        if include_bul_details:
            coros["bul"] = self.bul.get_municipality_stats(municipality)

        remaining_budget = max(0.0, deadline - time.monotonic())
        outcomes = await _gather_with_budget(coros, timeout=remaining_budget)
        agcom_stats, connetti_stats, bul_stats = _unwrap_municipal_outcomes(
            outcomes,
            include_bul_details,
        )

        enabled_stats = [
            s for s in (agcom_stats, connetti_stats, bul_stats) if s.status != "skipped"
        ]
        top_status: ResponseStatus = (
            "error" if enabled_stats and all(s.status == "error" for s in enabled_stats) else "ok"
        )
        return MunicipalityCoverageResponse(
            status=top_status,
            query=query,
            municipality=municipality,
            agcom=agcom_stats,
            connetti=connetti_stats,
            bul=bul_stats,
            caveats=caveats,
        )

    @staticmethod
    def _municipality_resolution_early_response(
        *,
        query: dict[str, Any],
        municipality: MunicipalityRef | None,
        candidates: list[DisambiguationCandidate],
        caveats: list[str],
        resolve_error: str | None,
    ) -> MunicipalityCoverageResponse | None:
        if resolve_error == "timeout":
            return MunicipalityCoverageResponse(status="error", query=query, caveats=caveats)
        if resolve_error is not None:
            return MunicipalityCoverageResponse(
                status="error",
                query=query,
                caveats=[f"Failed to load ISTAT municipality dataset: {resolve_error}"],
            )
        if candidates:
            return MunicipalityCoverageResponse(
                status="ambiguous",
                query=query,
                disambiguation_candidates=candidates,
                caveats=[
                    *caveats,
                    "Multiple municipalities matched; specify 'provincia' or a 6-digit ISTAT code.",
                ],
            )
        if municipality is None:
            return MunicipalityCoverageResponse(status="not_found", query=query, caveats=caveats)
        return None


def _extract_lifespan_service(ctx: Context | None) -> FibraItaliaService | None:
    if ctx is None:
        return None
    try:
        lifespan_ctx = ctx.request_context.lifespan_context
    except (AttributeError, ValueError):
        return None
    return lifespan_ctx if isinstance(lifespan_ctx, FibraItaliaService) else None


def _build_fastmcp_instance(
    log_level: Literal["DEBUG", "WARNING"],
    server_kwargs: dict[str, Any],
) -> FastMCP:
    try:
        return FastMCP(
            "fibra-italia-mcp",
            version=__version__,
            log_level=log_level,
            **server_kwargs,
        )
    except TypeError:  # pragma: no cover - compatibility with mcp 1.x signatures
        try:
            return FastMCP("fibra-italia-mcp", log_level=log_level, **server_kwargs)
        except TypeError:
            return FastMCP("fibra-italia-mcp", **server_kwargs)


def _tool_accepts_annotations(tool_decorator: Any) -> bool:
    try:
        sig = inspect.signature(tool_decorator)
    except (TypeError, ValueError):
        return True
    if "annotations" in sig.parameters:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())


def _register_tool(
    mcp: Any,
    fn: Callable[..., Any],
    *,
    annotations: Any = None,
) -> Any:
    if annotations is not None and _tool_accepts_annotations(mcp.tool):
        try:
            decorator = mcp.tool(annotations=annotations)
        except TypeError:
            logger.debug(
                "MCP SDK tool() rejected annotations kwarg; registering %s without annotations",
                getattr(fn, "__name__", "<tool>"),
            )
        else:
            return decorator(fn)
    return mcp.tool()(fn)


def create_mcp_server(service: FibraItaliaService | None = None) -> FastMCP:
    """Create the fibra-italia-mcp server exposing strictly 2 MCP tools."""

    @asynccontextmanager
    async def _lifespan(_server: Any) -> AsyncGenerator[FibraItaliaService, None]:
        if service is not None:
            yield service
            return
        managed = FibraItaliaService()
        try:
            yield managed
        finally:
            await managed.aclose()

    log_level: Literal["DEBUG", "WARNING"] = (
        "DEBUG" if is_env_truthy("FIBRA_ITALIA_DEBUG") else "WARNING"
    )
    server_kwargs: dict[str, Any] = {
        "lifespan": _lifespan,
        "instructions": (
            "Italian fiber-optic (FTTH/FTTC/FWA) coverage server combining AGCOM, "
            "Connetti Italia PNRR Italia a 1 Giga, Infratel BUL, ISTAT, and optional "
            "live commercial Aruba sellability checks."
        ),
    }
    mcp = _build_fastmcp_instance(log_level, server_kwargs)

    async def _acquire_service(
        ctx: Context | None,
    ) -> tuple[FibraItaliaService, bool]:
        lifespan_svc = _extract_lifespan_service(ctx)
        if lifespan_svc is not None:
            return lifespan_svc, False
        if service is not None:
            return service, False
        return FibraItaliaService(), True

    async def check_address_fiber(
        comune: str,
        indirizzo: str,
        civico: str | None = None,
        provincia: str | None = None,
        include_live_check: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Check real FTTH/FTTC/FWA fiber availability at an Italian civic address.

        Combines live commercial sellability (Aruba Connectivity, unless disabled via
        `include_live_check=False` or `FIBRA_ITALIA_INSTITUTIONAL_ONLY=1`), official
        AGCOM Visura 20m cell data, and Connetti Italia PNRR Italia a 1 Giga civic
        status into a deterministic consensus verdict.

        Args:
            comune: Italian municipality name, 4-to-6 digit ISTAT code (including historic
                pre-2026 Sardegna codes like '090047'/'90047' -> Olbia and Legge 84/2021
                cross-region transfer codes '041033'/'41033' -> '099030' Montecopiolo RN
                and '041060'/'41060' -> '099031' Sassofeltrio RN, with Connetti procom2021
                fallback), or 4-char cadastral code. Must be an administrative comune,
                not a frazione (e.g. 'Venezia', not 'Mestre').
            indirizzo: Street name (e.g. 'Via Torino', or 'Via Torino, 2' when civico
                is omitted).
            civico: Civic number including any exponent/color (e.g. '2', '2/A',
                '10 rosso', 'snc'). Optional only if cleanly appended to `indirizzo`.
            provincia: Optional 2-letter province sigla (e.g. 'MI', 'BG') or full
                province name to disambiguate homonym municipalities (e.g. 'Castro').
            include_live_check: Whether to run the live commercial Aruba sellability
                check (default True; overridden to False if
                FIBRA_ITALIA_INSTITUTIONAL_ONLY=1).
        """
        svc, should_close = await _acquire_service(ctx)
        try:
            response = await svc.check_address_fiber(
                comune=comune,
                indirizzo=indirizzo,
                civico=civico,
                provincia=provincia,
                include_live_check=include_live_check,
            )
            return response.model_dump(mode="json")
        finally:
            if should_close:
                await svc.aclose()

    async def get_municipality_coverage(
        comune: str,
        provincia: str | None = None,
        include_bul_details: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get official fiber-optic coverage percentages and public-plan progress for a comune.

        Returns official AGCOM FTTH coverage percentages (DESI% and 20m grid%),
        households/addresses/cells covered, Connetti Italia PNRR Italia a 1 Giga
        progress and assigned lot operator, and optionally Infratel BUL white-area
        fiber/wireless/PCN work progress.

        Args:
            comune: Italian municipality name, 4-to-6 digit ISTAT code (including historic
                pre-2026 Sardegna codes like '090047'/'90047' -> Olbia and Legge 84/2021
                cross-region transfer codes '041033'/'41033' -> '099030' Montecopiolo RN
                and '041060'/'41060' -> '099031' Sassofeltrio RN, with Connetti procom2021
                fallback), or 4-char cadastral code.
            provincia: Optional 2-letter province sigla (e.g. 'BG', 'LE') or province
                name to disambiguate homonym municipalities.
            include_bul_details: Whether to fetch Infratel BUL white-area work progress
                (default True).
        """
        svc, should_close = await _acquire_service(ctx)
        try:
            response = await svc.get_municipality_coverage(
                comune=comune,
                provincia=provincia,
                include_bul_details=include_bul_details,
            )
            return response.model_dump(mode="json")
        finally:
            if should_close:
                await svc.aclose()

    _register_tool(mcp, check_address_fiber, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    _register_tool(mcp, get_municipality_coverage, annotations=_READ_ONLY_TOOL_ANNOTATIONS)

    return mcp


def run_stdio() -> None:
    """Create and run the fibra-italia-mcp server over stdio transport."""
    server = create_mcp_server()
    server.run(transport="stdio")


__all__ = [
    "DEFAULT_CIVIC_TIMEOUT_SECONDS",
    "DEFAULT_MUNICIPAL_TIMEOUT_SECONDS",
    "MAX_LOCATION_INPUT_LENGTH",
    "MAX_QUALIFIER_INPUT_LENGTH",
    "FibraItaliaService",
    "create_mcp_server",
    "run_stdio",
]
