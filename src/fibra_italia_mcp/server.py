"""FastMCP / MCPServer wiring and service orchestration for fibra-italia-mcp."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import httpx

try:
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import Context, FastMCP  # type: ignore[import-not-found,no-redef]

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
)
from fibra_italia_mcp.normalization import normalize_istat_code, parse_address_and_civico
from fibra_italia_mcp.sources import create_stateless_client
from fibra_italia_mcp.sources.agcom import AgcomClient
from fibra_italia_mcp.sources.aruba import ArubaClient
from fibra_italia_mcp.sources.bul import BulClient
from fibra_italia_mcp.sources.connetti import ConnettiClient
from fibra_italia_mcp.sources.istat import IstatRepository

logger = logging.getLogger(__name__)

_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
DEFAULT_CIVIC_TIMEOUT_SECONDS: float = 25.0
DEFAULT_MUNICIPAL_TIMEOUT_SECONDS: float = 30.0


def _is_env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_VALUES


def _is_debug_enabled() -> bool:
    return _is_env_truthy("FIBRA_ITALIA_DEBUG")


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


async def _gather_with_budget(
    coros: dict[str, Coroutine[Any, Any, Any]],
    *,
    timeout: float,
) -> dict[str, tuple[Any, Exception | None]]:
    """Run named coroutines concurrently with an overall budget preserving completed results."""
    if not coros:
        return {}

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

    outcomes: dict[str, tuple[Any, Exception | None]] = {}
    for task in done:
        name = task_to_name[task]
        try:
            outcomes[name] = (task.result(), None)
        except Exception as exc:
            outcomes[name] = (None, exc)

    for task in pending:
        name = task_to_name[task]
        outcomes[name] = (
            None,
            TimeoutError(f"Timed out after {timeout:.1f}s overall lookup budget"),
        )

    return outcomes


class FibraItaliaService:
    """Dependency-injectable orchestrator for Italian civic & municipal fiber coverage."""

    def __init__(
        self,
        *,
        disk_cache: DiskCache | None = None,
        civic_cache: TTLLRUCache | None = None,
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
        self.civic_cache: TTLLRUCache = (
            civic_cache
            if civic_cache is not None
            else TTLLRUCache(maxsize=256, ttl_seconds=900.0)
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
            else AgcomClient(self.http_client, self.disk_cache, civic_cache=self.civic_cache)
        )
        self.connetti: ConnettiClient = (
            connetti
            if connetti is not None
            else ConnettiClient(self.http_client, self.disk_cache)
        )
        self.bul: BulClient = (
            bul if bul is not None else BulClient(self.http_client, self.disk_cache)
        )
        self.aruba: ArubaClient = (
            aruba if aruba is not None else ArubaClient(civic_cache=self.civic_cache)
        )
        self.institutional_only: bool = (
            _is_env_truthy("FIBRA_ITALIA_INSTITUTIONAL_ONLY")
            if institutional_only is None
            else institutional_only
        )
        self.civic_timeout_seconds: float = civic_timeout_seconds
        self.municipal_timeout_seconds: float = municipal_timeout_seconds

    async def aclose(self) -> None:
        """Close owned HTTP resources cleanly."""
        if self._owns_http_client and not self.http_client.is_closed:
            await self.http_client.aclose()

    async def _resolve_municipality(
        self,
        comune: str,
        provincia: str | None = None,
    ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate], list[str], str | None]:
        """Resolve municipality via ISTAT with reverse historic Sardegna procom2021 fallback.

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

        # Reverse historic pre-2026 Sardegna ISTAT code fallback (e.g. 090047 -> Olbia 113017)
        if raw.isdigit() and 5 <= len(raw) <= 6:
            try:
                historic = await self.connetti.resolve_historic_code(raw)
            except Exception as exc:
                logger.warning(
                    "Connetti historic code fallback failed (%s)",
                    type(exc).__name__,
                )
                historic = None

            if historic is not None:
                hist_name, hist_region = historic
                try:
                    mapped = await self.istat.resolve_by_name_and_region(
                        hist_name,
                        hist_region,
                    )
                except Exception as exc:
                    logger.warning(
                        "ISTAT name+region lookup failed during historic fallback (%s)",
                        type(exc).__name__,
                    )
                    mapped = None

                if mapped is not None:
                    hist_padded = normalize_istat_code(raw)
                    caveats.append(
                        f"Translated historic pre-2026 ISTAT code '{hist_padded}' to 2026 "
                        f"ISTAT code '{mapped.codice_istat}' "
                        f"({mapped.comune}, {mapped.sigla_provincia})."
                    )
                    return mapped, [], caveats, None

        if not caveats:
            caveats.append(
                f"Municipality '{raw}' was not found in ISTAT anagrafica. "
                "If this is a frazione or locality, pass the parent administrative comune name."
            )
        return None, [], caveats, None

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

        if not comune or not comune.strip() or not indirizzo or not indirizzo.strip():
            return AddressFiberResponse(
                status="invalid_input",
                query=query,
                caveats=["Both 'comune' and 'indirizzo' must be non-empty strings."],
            )

        try:
            parsed = parse_address_and_civico(indirizzo, civico)
        except ValueError as exc:
            return AddressFiberResponse(
                status="invalid_input",
                query=query,
                caveats=[
                    f"Invalid civic number ('civico'): {exc}. "
                    "Provide a valid Italian civic number (e.g., '14', '2/A', '10 rosso', 'snc')."
                ],
            )

        if not parsed.street or parsed.civic_key is None or not parsed.civico:
            return AddressFiberResponse(
                status="invalid_input",
                query=query,
                caveats=[
                    "Missing civic number ('civico'). Provide it via the 'civico' parameter "
                    "or after a comma (e.g., 'Via 20 Settembre, 14')."
                ],
            )

        query["parsed_street"] = parsed.street
        query["parsed_civico"] = parsed.civico
        if parsed.unit_info:
            query["unit_info"] = parsed.unit_info

        if _is_debug_enabled():
            logger.debug(
                "check_address_fiber query comune=%r street=%r civico=%r",
                comune,
                parsed.street,
                parsed.civico,
            )

        municipality, candidates, caveats, resolve_error = await self._resolve_municipality(
            comune,
            provincia,
        )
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
            return AddressFiberResponse(
                status="not_found",
                query=query,
                caveats=caveats,
            )

        if parsed.unit_info:
            caveats.append(
                f"Internal unit qualifier '{parsed.unit_info}' was stripped for civic matching."
            )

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

        if effective_live:
            coros["aruba_live"] = self.aruba.check_address(
                municipality,
                parsed.street,
                parsed.civico,
                civic_key=parsed.civic_key,
            )
        else:
            if self.institutional_only:
                reason = "Disabled by FIBRA_ITALIA_INSTITUTIONAL_ONLY environment setting."
                caveats.append(reason)
            else:
                reason = "Skipped because include_live_check=False."
            live_result = _civic_skipped_result("aruba_live", "live_commercial", reason)

        outcomes = await _gather_with_budget(coros, timeout=self.civic_timeout_seconds)

        if effective_live:
            res_val, res_err = outcomes["aruba_live"]
            if res_err is not None:
                logger.warning("Aruba live check failed (%s)", type(res_err).__name__)
                live_result = _civic_error_result(
                    "aruba_live",
                    "live_commercial",
                    f"{type(res_err).__name__}: {res_err}",
                )
            else:
                live_result = res_val

        agcom_val, agcom_err = outcomes["agcom_visura_20m"]
        if agcom_err is not None:
            logger.warning("AGCOM Visura check failed (%s)", type(agcom_err).__name__)
            grid_result = _civic_error_result(
                "agcom_visura_20m",
                "institutional_grid_20m",
                f"{type(agcom_err).__name__}: {agcom_err}",
            )
        else:
            grid_result = agcom_val

        pnrr_val, pnrr_err = outcomes["connetti_pnrr_1g"]
        if pnrr_err is not None:
            logger.warning("Connetti PNRR civic check failed (%s)", type(pnrr_err).__name__)
            pnrr_result = _civic_error_result(
                "connetti_pnrr_1g",
                "pnrr_plan",
                f"{type(pnrr_err).__name__}: {pnrr_err}",
            )
        else:
            pnrr_result = pnrr_val

        verdict = compute_consensus(live_result, grid_result, pnrr_result)

        return AddressFiberResponse(
            status="ok",
            query=query,
            municipality=municipality,
            verdict=verdict,
            sources={
                "aruba_live": live_result,
                "agcom_visura_20m": grid_result,
                "connetti_pnrr_1g": pnrr_result,
            },
            caveats=caveats,
        )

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

        if not comune or not comune.strip():
            return MunicipalityCoverageResponse(
                status="invalid_input",
                query=query,
                caveats=["Parameter 'comune' must be a non-empty string."],
            )

        municipality, candidates, caveats, resolve_error = await self._resolve_municipality(
            comune,
            provincia,
        )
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
            return MunicipalityCoverageResponse(
                status="not_found",
                query=query,
                caveats=caveats,
            )

        coros: dict[str, Coroutine[Any, Any, Any]] = {
            "agcom": self.agcom.get_municipality_stats(municipality),
            "connetti": self.connetti.get_municipality_stats(municipality),
        }
        if include_bul_details:
            coros["bul"] = self.bul.get_municipality_stats(municipality)

        outcomes = await _gather_with_budget(coros, timeout=self.municipal_timeout_seconds)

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

        return MunicipalityCoverageResponse(
            status="ok",
            query=query,
            municipality=municipality,
            agcom=agcom_stats,
            connetti=connetti_stats,
            bul=bul_stats,
            caveats=caveats,
        )


def _extract_lifespan_service(ctx: Context | None) -> FibraItaliaService | None:
    if ctx is None:
        return None
    try:
        lifespan_ctx = ctx.request_context.lifespan_context
    except (AttributeError, ValueError):
        return None
    return lifespan_ctx if isinstance(lifespan_ctx, FibraItaliaService) else None


def create_mcp_server(service: FibraItaliaService | None = None) -> FastMCP:
    """Create the fibra-italia-mcp server exposing strictly 2 MCP tools."""

    @asynccontextmanager
    async def _lifespan(_server: Any) -> AsyncIterator[FibraItaliaService]:
        if service is not None:
            yield service
            return
        managed = FibraItaliaService()
        try:
            yield managed
        finally:
            await managed.aclose()

    server_kwargs: dict[str, Any] = {
        "lifespan": _lifespan,
        "instructions": (
            "Italian fiber-optic (FTTH/FTTC/FWA) coverage server combining AGCOM, "
            "Connetti Italia PNRR Italia a 1 Giga, Infratel BUL, ISTAT, and optional "
            "live commercial Aruba sellability checks."
        ),
    }
    try:
        mcp = FastMCP(
            "fibra-italia-mcp",
            version=__version__,
            log_level="WARNING",
            **server_kwargs,
        )
    except TypeError:  # pragma: no cover - compatibility with mcp 1.x signatures
        mcp = FastMCP("fibra-italia-mcp", **server_kwargs)

    async def _acquire_service(
        ctx: Context | None,
    ) -> tuple[FibraItaliaService, bool]:
        lifespan_svc = _extract_lifespan_service(ctx)
        if lifespan_svc is not None:
            return lifespan_svc, False
        if service is not None:
            return service, False
        return FibraItaliaService(), True

    @mcp.tool()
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
            comune: Italian municipality name, 6-digit ISTAT code (including historic
                pre-2026 Sardegna codes), or 4-char cadastral code. Must be an
                administrative comune, not a frazione (e.g. 'Venezia', not 'Mestre').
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

    @mcp.tool()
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
            comune: Italian municipality name, 6-digit ISTAT code (including historic
                pre-2026 Sardegna codes like '090047'), or 4-char cadastral code.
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

    return mcp


def run_stdio() -> None:
    """Create and run the fibra-italia-mcp server over stdio transport."""
    server = create_mcp_server()
    server.run(transport="stdio")


__all__ = [
    "DEFAULT_CIVIC_TIMEOUT_SECONDS",
    "DEFAULT_MUNICIPAL_TIMEOUT_SECONDS",
    "FibraItaliaService",
    "create_mcp_server",
    "run_stdio",
]
