"""Unit and MCP protocol tests for fibra_italia_mcp.server (zero live network)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from fibra_italia_mcp.cache import DiskCache, TTLLRUCache
from fibra_italia_mcp.models import (
    AgcomMunicipalStats,
    BulMunicipalStats,
    CivicSourceResult,
    ConnettiMunicipalStats,
    Coordinates,
    DisambiguationCandidate,
    MunicipalityRef,
)
from fibra_italia_mcp.server import (
    FibraItaliaService,
    _gather_with_budget,
    create_mcp_server,
)
from tests.conftest import extract_tool_payload


def _make_fake_service(
    tmp_path: Any,
    *,
    institutional_only: bool = False,
    civic_timeout_seconds: float = 25.0,
    municipal_timeout_seconds: float = 30.0,
) -> tuple[FibraItaliaService, dict[str, Any]]:
    """Build a FibraItaliaService with AsyncMock adapters (zero live network)."""
    istat = AsyncMock()
    agcom = AsyncMock()
    connetti = AsyncMock()
    bul = AsyncMock()
    aruba = AsyncMock()

    connetti.resolve_historic_code = AsyncMock(return_value=None)

    service = FibraItaliaService(
        disk_cache=DiskCache(tmp_path / "cache"),
        civic_cache=TTLLRUCache(maxsize=256, ttl_seconds=900.0),
        istat=istat,
        agcom=agcom,
        connetti=connetti,
        bul=bul,
        aruba=aruba,
        institutional_only=institutional_only,
        civic_timeout_seconds=civic_timeout_seconds,
        municipal_timeout_seconds=municipal_timeout_seconds,
    )
    mocks = {
        "istat": istat,
        "agcom": agcom,
        "connetti": connetti,
        "bul": bul,
        "aruba": aruba,
    }
    return service, mocks


class TestMcpToolSurface:
    async def test_list_tools_exposes_strictly_two_tools_with_expected_schemas(
        self,
        tmp_path: Any,
    ) -> None:
        service, _ = _make_fake_service(tmp_path)
        try:
            mcp_server = create_mcp_server(service=service)
            tools = await mcp_server.list_tools()

            tool_names = [t.name for t in tools]
            assert len(tools) == 2
            assert set(tool_names) == {"check_address_fiber", "get_municipality_coverage"}

            by_name = {t.name: t for t in tools}

            addr_schema = getattr(
                by_name["check_address_fiber"],
                "input_schema",
                getattr(by_name["check_address_fiber"], "inputSchema", {}),
            )
            assert set(addr_schema["properties"].keys()) == {
                "comune",
                "indirizzo",
                "civico",
                "provincia",
                "include_live_check",
            }
            assert set(addr_schema["required"]) == {"comune", "indirizzo"}

            muni_schema = getattr(
                by_name["get_municipality_coverage"],
                "input_schema",
                getattr(by_name["get_municipality_coverage"], "inputSchema", {}),
            )
            assert set(muni_schema["properties"].keys()) == {
                "comune",
                "provincia",
                "include_bul_details",
            }
            assert set(muni_schema["required"]) == {"comune"}
        finally:
            await service.aclose()


class TestCheckAddressFiberTool:
    async def test_corroborated_ftth_dual_wholesaler(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
                max_download_mbps=10000.0,
                max_upload_mbps=2500.0,
                egon_id="380000123456",
            )
            mocks["agcom"].check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["FiberCop", "Open Fiber"],
                max_download_mbps=1000.0,
                grid_20m_id="G20_MILANO_001",
                coordinates=Coordinates(lat=45.464, lon=9.189),
                data_date="2026-10-05",
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
                ftth_status="unknown",
                best_technology="UNKNOWN",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Milano", "indirizzo": "Via Torino", "civico": "2"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["municipality"]["codice_istat"] == "015146"
            assert payload["verdict"]["ftth_available"] == "yes"
            assert payload["verdict"]["real_sellable_ftth"] is True
            assert payload["verdict"]["confidence"] == "high"
            assert payload["verdict"]["best_technology"] == "FTTH"
            assert payload["verdict"]["wholesalers"] == ["FiberCop", "Open Fiber"]
            assert payload["verdict"]["max_download_mbps"] == 10000.0
            assert payload["verdict"]["max_upload_mbps"] == 2500.0
            assert payload["verdict"]["egon_id"] == "380000123456"
            assert payload["verdict"]["agcom_grid_20m_id"] == "G20_MILANO_001"
            assert set(payload["sources"].keys()) == {
                "aruba_live",
                "agcom_visura_20m",
                "connetti_pnrr_1g",
            }
        finally:
            await service.aclose()

    async def test_fttc_only_corroborated(
        self,
        tmp_path: Any,
        zogno_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (zogno_ref, [], [])
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="unavailable",
                best_technology="FTTC",
                wholesalers=[],
                max_download_mbps=200.0,
                max_upload_mbps=20.0,
                estimated_download_mbps=95.0,
                estimated_upload_mbps=18.0,
                egon_id="380000999",
            )
            mocks["agcom"].check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="ok",
                ftth_status="unavailable",
                best_technology="FTTC",
                wholesalers=[],
                max_download_mbps=100.0,
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Zogno", "indirizzo": "Via Roma 1"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["verdict"]["ftth_available"] == "no"
            assert payload["verdict"]["real_sellable_ftth"] is False
            assert payload["verdict"]["confidence"] == "high"
            assert payload["verdict"]["best_technology"] == "FTTC"
            assert payload["verdict"]["wholesalers"] == []
            assert payload["verdict"]["max_download_mbps"] == 200.0
            assert payload["verdict"]["estimated_download_mbps"] == 95.0
        finally:
            await service.aclose()

    async def test_ambiguous_municipality_returns_candidates_without_calling_checkers(
        self,
        tmp_path: Any,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            candidates = [
                DisambiguationCandidate(
                    comune="Castro",
                    provincia="Bergamo",
                    sigla_provincia="BG",
                    regione="Lombardia",
                    codice_istat="016065",
                    codice_catastale="C337",
                ),
                DisambiguationCandidate(
                    comune="Castro",
                    provincia="Lecce",
                    sigla_provincia="LE",
                    regione="Puglia",
                    codice_istat="075096",
                    codice_catastale="M261",
                ),
            ]
            mocks["istat"].resolve_municipality.return_value = (None, candidates, [])

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Castro", "indirizzo": "Via Roma", "civico": "1"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ambiguous"
            assert len(payload["disambiguation_candidates"]) == 2
            assert payload["verdict"] is None
            mocks["aruba"].check_address.assert_not_called()
            mocks["agcom"].check_address.assert_not_called()
            mocks["connetti"].check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_unknown_frazione_returns_not_found_with_hint(
        self,
        tmp_path: Any,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (
                None,
                [],
                [
                    (
                        "Municipality 'Mestre' was not found in ISTAT anagrafica. "
                        "If this is a frazione or locality, pass the parent "
                        "administrative comune name."
                    )
                ],
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Mestre", "indirizzo": "Via Piave", "civico": "10"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "not_found"
            assert payload["municipality"] is None
            assert any("frazione" in c.lower() for c in payload["caveats"])
            mocks["aruba"].check_address.assert_not_called()
            mocks["agcom"].check_address.assert_not_called()
            mocks["connetti"].check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_missing_civico_on_numbered_street_returns_invalid_input(
        self,
        tmp_path: Any,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Milano", "indirizzo": "Via 20 Settembre"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "invalid_input"
            assert payload["verdict"] is None
            assert any("civico" in c.lower() for c in payload["caveats"])
            mocks["istat"].resolve_municipality.assert_not_called()
            mocks["aruba"].check_address.assert_not_called()
            mocks["agcom"].check_address.assert_not_called()
            mocks["connetti"].check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_include_live_check_false_skips_aruba(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["agcom"].check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["FiberCop"],
                max_download_mbps=1000.0,
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {
                    "comune": "Milano",
                    "indirizzo": "Via Torino",
                    "civico": "2",
                    "include_live_check": False,
                },
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["sources"]["aruba_live"]["status"] == "skipped"
            assert payload["verdict"]["real_sellable_ftth"] is None
            assert payload["verdict"]["ftth_available"] == "yes"
            assert payload["verdict"]["wholesalers"] == ["FiberCop"]
            mocks["aruba"].check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_institutional_only_env_forces_live_check_disabled(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        milano_ref: MunicipalityRef,
    ) -> None:
        monkeypatch.setenv("FIBRA_ITALIA_INSTITUTIONAL_ONLY", "1")
        istat = AsyncMock()
        agcom = AsyncMock()
        connetti = AsyncMock()
        bul = AsyncMock()
        aruba = AsyncMock()
        connetti.resolve_historic_code = AsyncMock(return_value=None)

        service = FibraItaliaService(
            disk_cache=DiskCache(tmp_path / "cache"),
            istat=istat,
            agcom=agcom,
            connetti=connetti,
            bul=bul,
            aruba=aruba,
        )
        try:
            assert service.institutional_only is True
            istat.resolve_municipality.return_value = (milano_ref, [], [])
            agcom.check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
                max_download_mbps=1000.0,
            )
            connetti.check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {
                    "comune": "Milano",
                    "indirizzo": "Via Torino",
                    "civico": "2",
                    "include_live_check": True,
                },
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["sources"]["aruba_live"]["status"] == "skipped"
            assert payload["verdict"]["real_sellable_ftth"] is None
            aruba.check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_partial_source_failure_agcom_down_while_aruba_and_connetti_succeed(
        self,
        tmp_path: Any,
        zogno_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (zogno_ref, [], [])
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
                max_download_mbps=2500.0,
                max_upload_mbps=1000.0,
            )
            mocks["agcom"].check_address.side_effect = RuntimeError("AGCOM maintenance window")
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
                max_download_mbps=1000.0,
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Zogno", "indirizzo": "Via Ripa", "civico": "1"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["sources"]["agcom_visura_20m"]["status"] == "error"
            assert "RuntimeError" in payload["sources"]["agcom_visura_20m"]["error"]
            assert payload["verdict"]["ftth_available"] == "yes"
            assert payload["verdict"]["real_sellable_ftth"] is True
            assert payload["verdict"]["confidence"] == "high"
            assert payload["verdict"]["wholesalers"] == ["Open Fiber"]
            assert payload["verdict"]["max_download_mbps"] == 2500.0
        finally:
            await service.aclose()

    async def test_overall_timeout_preserves_completed_sources(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path, civic_timeout_seconds=0.05)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])

            async def _slow_agcom(*_args: Any, **_kwargs: Any) -> CivicSourceResult:
                await asyncio.sleep(5.0)
                raise AssertionError("should have timed out")

            mocks["agcom"].check_address.side_effect = _slow_agcom
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["FiberCop"],
                max_download_mbps=2500.0,
                max_upload_mbps=1000.0,
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "check_address_fiber",
                {"comune": "Milano", "indirizzo": "Via Torino", "civico": "2"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["sources"]["agcom_visura_20m"]["status"] == "error"
            assert "timeout" in payload["sources"]["agcom_visura_20m"]["error"].lower()
            assert payload["sources"]["aruba_live"]["status"] == "ok"
            assert payload["verdict"]["ftth_available"] == "yes"
            assert payload["verdict"]["real_sellable_ftth"] is True
        finally:
            await service.aclose()


class TestGetMunicipalityCoverageTool:
    async def test_unique_municipality_returns_agcom_connetti_bul(
        self,
        tmp_path: Any,
        zogno_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (zogno_ref, [], [])
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="ok",
                ftth_coverage_desi_pct=78.5,
                ftth_coverage_20m_pct=81.2,
                resident_households=3800,
                ftth_households=2983,
                data_date="2026-09-30",
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(
                    status="ok",
                    procom_2021="016246",
                    assigned_operator="Open Fiber",
                    lot_id="6",
                    civici_total=450,
                    civici_connessi=400,
                    completion_pct=88.89,
                ),
                "16246",
            )
            mocks["bul"].get_municipality_stats.return_value = BulMunicipalStats(
                status="ok",
                bul_city_id="16246",
                fiber_status="terminato",
                wireless_status="terminato",
                pcn_status="operativo",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "get_municipality_coverage",
                {"comune": "Zogno"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["municipality"]["codice_istat"] == "016246"
            assert payload["agcom"]["ftth_coverage_desi_pct"] == 78.5
            assert payload["connetti"]["assigned_operator"] == "Open Fiber"
            assert payload["bul"]["status"] == "ok"
            assert payload["bul"]["fiber_status"] == "terminato"
        finally:
            await service.aclose()

    async def test_ambiguous_municipality_returns_candidates(
        self,
        tmp_path: Any,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            candidates = [
                DisambiguationCandidate(
                    comune="Castro",
                    provincia="Bergamo",
                    sigla_provincia="BG",
                    regione="Lombardia",
                    codice_istat="016065",
                    codice_catastale="C337",
                ),
                DisambiguationCandidate(
                    comune="Castro",
                    provincia="Lecce",
                    sigla_provincia="LE",
                    regione="Puglia",
                    codice_istat="075096",
                    codice_catastale="M261",
                ),
            ]
            mocks["istat"].resolve_municipality.return_value = (None, candidates, [])

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "get_municipality_coverage",
                {"comune": "Castro"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ambiguous"
            assert len(payload["disambiguation_candidates"]) == 2
            mocks["agcom"].get_municipality_stats.assert_not_called()
            mocks["connetti"].get_municipality_stats.assert_not_called()
            mocks["bul"].get_municipality_stats.assert_not_called()
        finally:
            await service.aclose()

    async def test_historic_sardegna_code_resolves_to_2026_olbia_with_caveat(
        self,
        tmp_path: Any,
        olbia_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (None, [], [])
            mocks["connetti"].resolve_historic_code.return_value = ("Olbia", "Sardegna")
            mocks["istat"].resolve_by_name_and_region.return_value = olbia_ref
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="ok",
                ftth_coverage_desi_pct=84.0,
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(
                    status="ok",
                    procom_2021="090047",
                    assigned_operator="FiberCop",
                    civici_total=1200,
                    civici_connessi=900,
                ),
                "90047",
            )
            mocks["bul"].get_municipality_stats.return_value = BulMunicipalStats(
                status="ok",
                bul_city_id="90047",
                fiber_status="terminato",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "get_municipality_coverage",
                {"comune": "090047"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["municipality"]["codice_istat"] == "113017"
            assert payload["municipality"]["comune"] == "Olbia"
            assert any("090047" in c and "113017" in c for c in payload["caveats"])
            mocks["connetti"].resolve_historic_code.assert_awaited_once_with("090047")
            mocks["istat"].resolve_by_name_and_region.assert_awaited_once_with("Olbia", "Sardegna")
        finally:
            await service.aclose()

    async def test_include_bul_details_false_skips_bul(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="ok",
                ftth_coverage_desi_pct=96.5,
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(status="ok", procom_2021="015146"),
                "15146",
            )

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "get_municipality_coverage",
                {"comune": "Milano", "include_bul_details": False},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["bul"]["status"] == "skipped"
            mocks["bul"].get_municipality_stats.assert_not_called()
        finally:
            await service.aclose()

    async def test_partial_source_failure_isolates_bul_error(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="ok",
                ftth_coverage_desi_pct=96.5,
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(status="ok", procom_2021="015146"),
                "15146",
            )
            mocks["bul"].get_municipality_stats.side_effect = ConnectionError("BUL offline")

            mcp_server = create_mcp_server(service=service)
            result = await mcp_server.call_tool(
                "get_municipality_coverage",
                {"comune": "Milano"},
            )
            payload = extract_tool_payload(result)

            assert payload["status"] == "ok"
            assert payload["agcom"]["status"] == "ok"
            assert payload["connetti"]["status"] == "ok"
            assert payload["bul"]["status"] == "error"
            assert "ConnectionError" in payload["bul"]["error"]
            # Ensure output is valid JSON-serializable
            json.dumps(payload)
        finally:
            await service.aclose()


class TestGatherWithBudgetCancellation:
    async def test_outer_cancellation_cancels_and_awaits_all_child_tasks(self) -> None:
        """CR-7: cancelling _gather_with_budget must cancel and await all unfinished child tasks."""
        started = asyncio.Event()
        cancelled_flags: dict[str, bool] = {"a": False, "b": False}

        async def _slow_child(name: str) -> str:
            started.set()
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                cancelled_flags[name] = True
                raise
            else:
                return name

        outer = asyncio.create_task(
            _gather_with_budget(
                {"a": _slow_child("a"), "b": _slow_child("b")},
                timeout=30.0,
            )
        )
        await started.wait()
        # Let both child tasks enter sleep
        await asyncio.sleep(0)

        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

        assert cancelled_flags == {"a": True, "b": True}


class TestServerRound2Regressions:
    async def test_r2a3_all_enabled_civic_sources_error_returns_top_level_error(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        """R2A-3: top-level status='error' when all non-skipped civic sources error."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="error",
                error="Aruba 503",
            )
            mocks["agcom"].check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="error",
                error="AGCOM 503",
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="error",
                error="Connetti 503",
            )

            resp_all = await service.check_address_fiber("Milano", "Via Torino", "2")
            assert resp_all.status == "error"

            resp_inst = await service.check_address_fiber(
                "Milano", "Via Torino", "2", include_live_check=False
            )
            assert resp_inst.sources["aruba_live"].status == "skipped"
            assert resp_inst.status == "error"
        finally:
            await service.aclose()

    async def test_r2a3_all_enabled_municipal_sources_error_returns_top_level_error(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        """R2A-3: top-level status='error' when all non-skipped municipal sources error."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="error", error="AGCOM down"
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(status="error", error="Connetti down"),
                None,
            )
            mocks["bul"].get_municipality_stats.return_value = BulMunicipalStats(
                status="error", error="BUL down"
            )

            resp_all = await service.get_municipality_coverage("Milano")
            assert resp_all.status == "error"

            resp_no_bul = await service.get_municipality_coverage(
                "Milano", include_bul_details=False
            )
            assert resp_no_bul.bul is not None
            assert resp_no_bul.bul.status == "skipped"
            assert resp_no_bul.status == "error"
        finally:
            await service.aclose()

    async def test_r2a5_dedicated_civic_caches_for_agcom_and_aruba(
        self,
        tmp_path: Any,
    ) -> None:
        """R2A-5: AgcomClient and ArubaClient get dedicated TTLLRUCache instances by default."""
        service = FibraItaliaService(disk_cache=DiskCache(tmp_path / "cache"))
        try:
            assert service.agcom_civic_cache is not service.aruba_civic_cache
            assert service.agcom._civic_cache is service.agcom_civic_cache
            assert service.aruba._civic_cache is service.aruba_civic_cache
        finally:
            await service.aclose()

    async def test_r2a10_tools_expose_readonly_annotations_and_debug_log_level(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R2A-10 & R2C-9: ToolAnnotations on both tools and FIBRA_ITALIA_DEBUG log_level."""
        import fibra_italia_mcp.server as server_mod

        monkeypatch.setenv("FIBRA_ITALIA_DEBUG", "true")
        service, _ = _make_fake_service(tmp_path)
        try:
            mcp_server = create_mcp_server(service=service)
            tools = await mcp_server.list_tools()
            for tool in tools:
                assert tool.annotations is not None
                ann = tool.annotations.model_dump(by_alias=True)
                assert ann["readOnlyHint"] is True
                assert ann["destructiveHint"] is False
                assert ann["idempotentHint"] is True
                assert ann["openWorldHint"] is True

            # Verify log_level="DEBUG" is passed and preserved across mcp 1.x fallback
            captured_calls: list[dict[str, Any]] = []
            real_fastmcp = server_mod.FastMCP

            def _capturing_fastmcp(*args: Any, **kwargs: Any) -> Any:
                captured_calls.append(dict(kwargs))
                if "version" in kwargs:
                    raise TypeError("unexpected keyword argument 'version'")
                return real_fastmcp(*args, **kwargs)

            monkeypatch.setattr(server_mod, "FastMCP", _capturing_fastmcp)
            create_mcp_server(service=service)
            assert len(captured_calls) == 2
            assert captured_calls[0]["log_level"] == "DEBUG"
            assert captured_calls[1]["log_level"] == "DEBUG"

            captured_calls.clear()
            monkeypatch.delenv("FIBRA_ITALIA_DEBUG", raising=False)
            create_mcp_server(service=service)
            assert captured_calls[0]["log_level"] == "WARNING"
            assert captured_calls[1]["log_level"] == "WARNING"
        finally:
            await service.aclose()

    async def test_r2a13_shared_deadline_carries_over_from_resolve_to_sources(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        """R2A-13 & R3C-4: source fan-out receives remaining budget after _resolve_municipality."""
        service, mocks = _make_fake_service(tmp_path, civic_timeout_seconds=0.25)
        try:
            blocker = asyncio.Event()

            async def _slow_resolve(*_args: Any, **_kwargs: Any) -> Any:
                await asyncio.sleep(0.08)
                return (milano_ref, [], [])

            async def _slow_source(*_args: Any, **_kwargs: Any) -> CivicSourceResult:
                await blocker.wait()
                return CivicSourceResult(
                    source="agcom_visura_20m",
                    source_kind="institutional_grid_20m",
                    status="ok",
                )

            mocks["istat"].resolve_municipality.side_effect = _slow_resolve
            mocks["agcom"].check_address.side_effect = _slow_source
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            resp = await service.check_address_fiber("Milano", "Via Torino", "2")
            assert resp.status == "ok"
            # AGCOM blocked indefinitely against remaining ~0.17s budget, so it must time out
            assert resp.sources["agcom_visura_20m"].status == "error"
            assert "timed out" in (resp.sources["agcom_visura_20m"].error or "").lower()
            assert resp.sources["aruba_live"].status == "ok"
        finally:
            await service.aclose()

    async def test_r2a13_gather_with_budget_handles_self_cancelled_task(self) -> None:
        """R2A-13: internally cancelled child task maps to error without discarding siblings."""

        async def _self_cancel() -> str:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)
            return "unreachable"

        async def _fast_ok() -> str:
            return "completed"

        outcomes = await _gather_with_budget(
            {"cancelled": _self_cancel(), "ok": _fast_ok()},
            timeout=2.0,
        )
        assert outcomes["ok"] == ("completed", None)
        assert outcomes["cancelled"][0] is None
        assert outcomes["cancelled"][1] is not None

    async def test_r2a13_municipality_resolution_respects_deadline_and_timeout(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        """R2A-13: shared deadline covers _resolve_municipality + source fan-out."""
        service, mocks = _make_fake_service(
            tmp_path,
            civic_timeout_seconds=0.05,
            municipal_timeout_seconds=0.05,
        )
        try:

            async def _slow_resolve(*_args: Any, **_kwargs: Any) -> Any:
                await asyncio.sleep(2.0)
                return (milano_ref, [], [])

            mocks["istat"].resolve_municipality.side_effect = _slow_resolve

            civic_resp = await service.check_address_fiber("Milano", "Via Torino", "2")
            assert civic_resp.status == "error"
            assert any("timed out" in c.lower() for c in civic_resp.caveats)

            muni_resp = await service.get_municipality_coverage("Milano")
            assert muni_resp.status == "error"
            assert any("timed out" in c.lower() for c in muni_resp.caveats)
        finally:
            await service.aclose()

    async def test_r2a13_not_found_caveat_not_suppressed_by_stale_cache_caveat(
        self,
        tmp_path: Any,
    ) -> None:
        """R2A-13: stale-cache caveat from ISTAT must not suppress municipality not-found caveat."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (
                None,
                [],
                ["ISTAT anagrafica served from stale cache (age=120s)."],
            )

            resp = await service.check_address_fiber("Mestre", "Via Piave", "10")
            assert resp.status == "not_found"
            assert any("stale cache" in c.lower() for c in resp.caveats)
            assert any("was not found in istat" in c.lower() for c in resp.caveats)
        finally:
            await service.aclose()

    async def test_r2a14_historic_istat_ascii_digits_and_4_to_6_len(
        self,
        tmp_path: Any,
        olbia_ref: MunicipalityRef,
    ) -> None:
        """R2A-14: historic ISTAT fallback requires ASCII digits with length 4..6."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (None, [], [])
            mocks["connetti"].resolve_historic_code.return_value = ("Olbia", "Sardegna")
            mocks["istat"].resolve_by_name_and_region.return_value = olbia_ref
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(status="ok")
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(status="ok"),
                "1001",
            )
            mocks["bul"].get_municipality_stats.return_value = BulMunicipalStats(status="ok")

            # 4-digit ASCII code triggers historic fallback
            resp_4 = await service.get_municipality_coverage("1001")
            assert resp_4.status == "ok"
            mocks["connetti"].resolve_historic_code.assert_awaited_once_with("1001")

            # Non-ASCII superscript digits must NOT trigger historic fallback
            mocks["connetti"].resolve_historic_code.reset_mock()
            resp_non_ascii = await service.get_municipality_coverage("¹²³⁴⁵")
            assert resp_non_ascii.status == "not_found"
            mocks["connetti"].resolve_historic_code.assert_not_awaited()
        finally:
            await service.aclose()

    @pytest.mark.parametrize(
        ("comune", "indirizzo", "civico", "provincia"),
        [
            ("A" * 257, "Via Torino", "2", None),
            ("Milano", "Via " + "A" * 255, "2", None),
            ("Milano", "Via Torino", "1" * 65, None),
            ("Milano", "Via Torino", "2", "M" * 65),
            ("Milano", "Via", "10", None),
            ("Milano", ",", "10", None),
        ],
    )
    async def test_r2a14_invalid_input_rejects_overlong_and_empty_body_streets(
        self,
        tmp_path: Any,
        comune: str,
        indirizzo: str,
        civico: str | None,
        provincia: str | None,
    ) -> None:
        """R2A-14: reject overlong parameters and streets with empty street_body_tokens."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            resp = await service.check_address_fiber(
                comune=comune,
                indirizzo=indirizzo,
                civico=civico,
                provincia=provincia,
            )
            assert resp.status == "invalid_input"
            mocks["istat"].resolve_municipality.assert_not_called()
        finally:
            await service.aclose()

    @pytest.mark.parametrize(
        ("comune", "provincia"),
        [
            ("A" * 257, None),
            ("Milano", "M" * 65),
        ],
    )
    async def test_r2a14_municipality_coverage_rejects_overlong_inputs(
        self,
        tmp_path: Any,
        comune: str,
        provincia: str | None,
    ) -> None:
        """R2A-14: get_municipality_coverage rejects overlong comune/provincia."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            resp = await service.get_municipality_coverage(comune=comune, provincia=provincia)
            assert resp.status == "invalid_input"
            mocks["istat"].resolve_municipality.assert_not_called()
        finally:
            await service.aclose()

    async def test_r2cr3_valid_comune_wrong_provincia_does_not_append_not_found_in_istat(
        self,
        tmp_path: Any,
    ) -> None:
        """R2-CR3: Milano with wrong provincia='TO' keeps provincia mismatch caveat only."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (
                None,
                [],
                ["No municipality named 'Milano' matched provincia 'TO'."],
            )

            addr_resp = await service.check_address_fiber(
                comune="Milano",
                indirizzo="Via Torino",
                civico="2",
                provincia="TO",
            )
            assert addr_resp.status == "not_found"
            assert any("matched provincia" in c.lower() for c in addr_resp.caveats)
            assert not any("was not found in istat" in c.lower() for c in addr_resp.caveats)

            muni_resp = await service.get_municipality_coverage(comune="Milano", provincia="TO")
            assert muni_resp.status == "not_found"
            assert any("matched provincia" in c.lower() for c in muni_resp.caveats)
            assert not any("was not found in istat" in c.lower() for c in muni_resp.caveats)
        finally:
            await service.aclose()


class TestServerRound3Regressions:
    async def test_r3a11_gather_with_budget_empty_zero_and_tiny_timeout_wording(self) -> None:
        """R3A-11 & R3D-7: empty dict, timeout<=0, and <0.05s exhausted budget wording."""
        assert await _gather_with_budget({}, timeout=1.0) == {}

        async def _never_runs() -> str:
            return "nope"

        outcomes_zero = await _gather_with_budget({"src": _never_runs()}, timeout=0.0)
        assert outcomes_zero["src"][0] is None
        assert isinstance(outcomes_zero["src"][1], TimeoutError)
        assert "exhausted" in str(outcomes_zero["src"][1]).lower()

        blocker = asyncio.Event()

        async def _blocked() -> str:
            await blocker.wait()
            return "done"

        outcomes_tiny = await _gather_with_budget({"src": _blocked()}, timeout=0.01)
        assert outcomes_tiny["src"][0] is None
        assert isinstance(outcomes_tiny["src"][1], TimeoutError)
        msg = str(outcomes_tiny["src"][1])
        assert "0.0s" not in msg
        assert "exhausted" in msg.lower()

    async def test_r3d7_resolve_municipality_exception_fallbacks(
        self,
        tmp_path: Any,
    ) -> None:
        """R3D-7: ISTAT and historic-code exceptions degrade gracefully."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            # 1. Primary ISTAT exception -> top-level error
            mocks["istat"].resolve_municipality.side_effect = RuntimeError("ISTAT offline")
            resp_err = await service.check_address_fiber("Milano", "Via Torino", "2")
            assert resp_err.status == "error"
            assert any("ISTAT offline" in c for c in resp_err.caveats)

            muni_err = await service.get_municipality_coverage("Milano")
            assert muni_err.status == "error"
            assert any("ISTAT offline" in c for c in muni_err.caveats)

            # 2. Historic Connetti lookup raises -> falls back to not_found
            mocks["istat"].resolve_municipality.side_effect = None
            mocks["istat"].resolve_municipality.return_value = (None, [], [])
            mocks["connetti"].resolve_historic_code.side_effect = RuntimeError("Connetti err")
            resp_hist_err = await service.get_municipality_coverage("090047")
            assert resp_hist_err.status == "not_found"

            # 3. ISTAT resolve_by_name_and_region raises -> falls back to not_found
            mocks["connetti"].resolve_historic_code.side_effect = None
            mocks["connetti"].resolve_historic_code.return_value = ("Olbia", "Sardegna")
            mocks["istat"].resolve_by_name_and_region.side_effect = RuntimeError("Lookup err")
            resp_name_err = await service.get_municipality_coverage("090047")
            assert resp_name_err.status == "not_found"
        finally:
            await service.aclose()

    async def test_r3d7_create_mcp_server_lifespan_and_ephemeral_cleanup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """R3D-7: lifespan manages service lifecycle and ephemeral tool calls close service."""
        import fibra_italia_mcp.server as server_mod

        created: list[FibraItaliaService] = []
        closed: list[FibraItaliaService] = []

        class _TrackedService(FibraItaliaService):
            def __init__(self) -> None:
                super().__init__(
                    disk_cache=DiskCache(tmp_path / "ephemeral_cache"),
                    istat=AsyncMock(),
                    agcom=AsyncMock(),
                    connetti=AsyncMock(),
                    bul=AsyncMock(),
                    aruba=AsyncMock(),
                )
                created.append(self)

            async def aclose(self) -> None:
                closed.append(self)
                await super().aclose()

        monkeypatch.setattr(server_mod, "FibraItaliaService", _TrackedService)

        # 1. Lifespan with service=None creates and closes managed service
        mcp_managed = create_mcp_server(service=None)
        lifespan_fn = getattr(mcp_managed, "_lifespan", None)
        if lifespan_fn is None:
            lifespan_fn = getattr(getattr(mcp_managed, "settings", None), "lifespan", None)
        if lifespan_fn is None:
            lifespan_fn = getattr(getattr(mcp_managed, "_mcp_server", None), "lifespan", None)
        assert lifespan_fn is not None

        async with lifespan_fn(mcp_managed) as yielded_svc:
            assert isinstance(yielded_svc, _TrackedService)
            assert yielded_svc in created
            assert yielded_svc not in closed
        assert len(closed) == 1

        # 2. Tool invocation without lifespan context creates & closes an ephemeral service
        result = await mcp_managed.call_tool(
            "check_address_fiber",
            {"comune": "", "indirizzo": "Via Torino", "civico": "2"},
        )
        payload = extract_tool_payload(result)
        assert payload["status"] == "invalid_input"
        assert len(created) == 2
        assert len(closed) == 2

        # 3. Tool docstring updated to 4-to-6 digit ISTAT code (R3C-7)
        tools = await mcp_managed.list_tools()
        for tool in tools:
            assert "4-to-6 digit ISTAT code" in (tool.description or "")


class TestServerRound4Regressions:
    @pytest.mark.parametrize(
        ("comune", "indirizzo", "civico", "provincia"),
        [
            ("Milano\x00", "Via Torino", "2", None),
            ("Milano", "Via Torino\r\nX-Injected: 1", "2", None),
            ("Milano", "Via Torino", "2\x1b[31m", None),
            ("Milano", "Via Torino", "2", "MI\x00"),
            ("\r\n", "Via Torino", "2", None),
            ("Milano", "Via Torino\x07", "2", None),
            ("Milano", "Via Torino", "2\x7f", None),
            ("Milano", "Via Torino", "2", "MI\r\n"),
        ],
    )
    async def test_r4a5_r4d5_check_address_rejects_control_chars(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        comune: str,
        indirizzo: str,
        civico: str | None,
        provincia: str | None,
    ) -> None:
        """R4A-5 & R4D-5: control characters in any address input return clean invalid_input."""
        monkeypatch.setenv("FIBRA_ITALIA_DEBUG", "1")
        service, mocks = _make_fake_service(tmp_path)
        try:
            with caplog.at_level("DEBUG"):
                resp = await service.check_address_fiber(
                    comune=comune,
                    indirizzo=indirizzo,
                    civico=civico,
                    provincia=provincia,
                )
            assert resp.status == "invalid_input"
            assert resp.verdict is None
            assert resp.caveats == ["Input contains disallowed control characters."]
            assert all(
                not any(ord(ch) < 32 or ord(ch) == 127 for ch in rec.getMessage())
                for rec in caplog.records
            )
            mocks["istat"].resolve_municipality.assert_not_called()
            mocks["aruba"].check_address.assert_not_called()
            mocks["agcom"].check_address.assert_not_called()
            mocks["connetti"].check_address.assert_not_called()
        finally:
            await service.aclose()

    @pytest.mark.parametrize(
        ("comune", "provincia"),
        [
            ("Milano\x00", None),
            ("\r\n", None),
            ("Milano\x1b[31m", None),
            ("Milano", "MI\r\n"),
            ("Milano", "MI\x7f"),
            ("Milano", "\x00"),
        ],
    )
    async def test_r4a5_r4d5_get_municipality_rejects_control_chars(
        self,
        tmp_path: Any,
        comune: str,
        provincia: str | None,
    ) -> None:
        """R4A-5 & R4D-5: control characters in municipality inputs return clean invalid_input."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            resp = await service.get_municipality_coverage(comune=comune, provincia=provincia)
            assert resp.status == "invalid_input"
            assert resp.municipality is None
            assert resp.caveats == ["Input contains disallowed control characters."]
            mocks["istat"].resolve_municipality.assert_not_called()
            mocks["agcom"].get_municipality_stats.assert_not_called()
            mocks["connetti"].get_municipality_stats.assert_not_called()
            mocks["bul"].get_municipality_stats.assert_not_called()
        finally:
            await service.aclose()

    async def test_r4c1_register_tool_signature_guard_and_typeerror_fallback(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R4C-1: _register_tool degrades cleanly when tool() lacks or rejects annotations=."""
        import fibra_italia_mcp.server as server_mod

        # 1. Explicit signature without `annotations` or **kwargs skips annotations kwarg
        class _OldSignatureMcp:
            def __init__(self) -> None:
                self.registered: list[Any] = []
                self.calls: list[dict[str, Any]] = []

            def tool(self, name: str | None = None, description: str | None = None) -> Any:
                self.calls.append({"name": name, "description": description})

                def _decorator(fn: Any) -> Any:
                    self.registered.append(fn)
                    return fn

                return _decorator

        old_mcp = _OldSignatureMcp()

        def _sample_tool() -> str:
            return "ok"

        server_mod._register_tool(
            old_mcp,
            _sample_tool,
            annotations=server_mod._READ_ONLY_TOOL_ANNOTATIONS or object(),
        )
        assert old_mcp.registered == [_sample_tool]
        assert len(old_mcp.calls) == 1

        # 2. Variadic **kwargs signature that raises TypeError on annotations= falls back cleanly
        class _TypeErrorAnnotationsMcp:
            def __init__(self) -> None:
                self.registered: list[Any] = []
                self.calls: list[dict[str, Any]] = []

            def tool(self, *_args: Any, **kwargs: Any) -> Any:
                self.calls.append(dict(kwargs))
                if "annotations" in kwargs:
                    raise TypeError(
                        "FastMCP.tool() got an unexpected keyword argument 'annotations'"
                    )

                def _decorator(fn: Any) -> Any:
                    self.registered.append(fn)
                    return fn

                return _decorator

        te_mcp = _TypeErrorAnnotationsMcp()
        server_mod._register_tool(
            te_mcp,
            _sample_tool,
            annotations=server_mod._READ_ONLY_TOOL_ANNOTATIONS or object(),
        )
        assert te_mcp.registered == [_sample_tool]
        assert len(te_mcp.calls) == 2
        assert "annotations" in te_mcp.calls[0]
        assert te_mcp.calls[1] == {}

        # 3. End-to-end create_mcp_server with a FastMCP whose .tool rejects annotations=
        real_fastmcp = server_mod.FastMCP

        def _no_annotations_fastmcp(*args: Any, **kwargs: Any) -> Any:
            instance = real_fastmcp(*args, **kwargs)
            real_tool = instance.tool

            def _wrapped_tool(*t_args: Any, **t_kwargs: Any) -> Any:
                if "annotations" in t_kwargs:
                    raise TypeError("unexpected keyword argument 'annotations'")
                return real_tool(*t_args, **t_kwargs)

            monkeypatch.setattr(instance, "tool", _wrapped_tool)
            return instance

        monkeypatch.setattr(server_mod, "FastMCP", _no_annotations_fastmcp)
        service, _ = _make_fake_service(tmp_path)
        try:
            mcp_server = create_mcp_server(service=service)
            tools = await mcp_server.list_tools()
            assert {t.name for t in tools} == {
                "check_address_fiber",
                "get_municipality_coverage",
            }
        finally:
            await service.aclose()


class TestServerRound5Regressions:
    def test_r5a11_register_tool_propagates_typeerror_from_decorator_binding(self) -> None:
        """R5A-11: narrow try/except TypeError to mcp.tool(annotations=...) only."""
        import fibra_italia_mcp.server as server_mod

        class _BindingErrorMcp:
            def __init__(self) -> None:
                self.tool_calls: list[dict[str, Any]] = []

            def tool(self, *_args: Any, **kwargs: Any) -> Any:
                self.tool_calls.append(dict(kwargs))

                def _decorator(_fn: Any) -> Any:
                    raise TypeError("unexpected binding error inside decorator(fn)")

                return _decorator

        mcp = _BindingErrorMcp()

        def _sample_tool() -> str:
            return "ok"

        with pytest.raises(TypeError, match="unexpected binding error"):
            server_mod._register_tool(
                mcp,
                _sample_tool,
                annotations=server_mod._READ_ONLY_TOOL_ANNOTATIONS or object(),
            )
        # Must NOT retry mcp.tool() without annotations when decorator(fn) raised TypeError
        assert len(mcp.tool_calls) == 1
        assert "annotations" in mcp.tool_calls[0]

    async def test_r5d9_validate_address_input_handles_parse_value_error(
        self,
        tmp_path: Any,
    ) -> None:
        """R5D-9: server.py:240-241 returns invalid_input when civico raises ValueError."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            resp = await service.check_address_fiber(
                comune="Milano",
                indirizzo="Via Torino",
                civico="ABC",
            )
            assert resp.status == "invalid_input"
            assert resp.verdict is None
            assert any("invalid civic number" in c.lower() for c in resp.caveats)
            mocks["istat"].resolve_municipality.assert_not_called()
            mocks["aruba"].check_address.assert_not_called()
            mocks["agcom"].check_address.assert_not_called()
            mocks["connetti"].check_address.assert_not_called()
        finally:
            await service.aclose()

    async def test_r5d9_check_address_fiber_records_unit_info_and_caveat(
        self,
        tmp_path: Any,
        milano_ref: MunicipalityRef,
    ) -> None:
        """R5D-9: server.py:583-584,618-621 records parsed.unit_info in query and caveats."""
        service, mocks = _make_fake_service(tmp_path)
        try:
            mocks["istat"].resolve_municipality.return_value = (milano_ref, [], [])
            mocks["aruba"].check_address.return_value = CivicSourceResult(
                source="aruba_live",
                source_kind="live_commercial",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
                max_download_mbps=2500.0,
            )
            mocks["agcom"].check_address.return_value = CivicSourceResult(
                source="agcom_visura_20m",
                source_kind="institutional_grid_20m",
                status="ok",
                ftth_status="available",
                best_technology="FTTH",
                wholesalers=["Open Fiber"],
            )
            mocks["connetti"].check_address.return_value = CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
            )

            resp = await service.check_address_fiber(
                comune="Milano",
                indirizzo="Via Torino",
                civico="2 int. 3",
            )
            assert resp.status == "ok"
            assert resp.query["parsed_street"] == "Via Torino"
            assert resp.query["parsed_civico"] == "2"
            assert resp.query["unit_info"] == "int. 3"
            assert any(
                "int. 3" in c and "stripped for civic matching" in c.lower() for c in resp.caveats
            )
        finally:
            await service.aclose()

    @pytest.mark.parametrize(
        ("historic_input", "expected_padded", "target_code", "expected_name"),
        [
            ("041033", "041033", "099030", "Montecopiolo"),
            ("41033", "041033", "099030", "Montecopiolo"),
            ("041060", "041060", "099031", "Sassofeltrio"),
        ],
    )
    async def test_r5d9_historic_cross_region_codes_resolve_directly_with_caveat(
        self,
        tmp_path: Any,
        historic_input: str,
        expected_padded: str,
        target_code: str,
        expected_name: str,
    ) -> None:
        """R5D-9: Legge 84/2021 historic ISTAT codes resolve to current Rimini municipalities."""
        service, mocks = _make_fake_service(tmp_path)
        target_ref = MunicipalityRef(
            codice_istat=target_code,
            pro_com_unpadded=target_code.lstrip("0"),
            comune=expected_name,
            provincia="Rimini",
            sigla_provincia="RN",
            regione="Emilia-Romagna",
            codice_regione="08",
            codice_catastale="F478" if expected_name == "Montecopiolo" else "I460",
        )
        try:

            async def _resolve_side_effect(
                code: str, _provincia: str | None = None
            ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate], list[str]]:
                if code == target_code:
                    return (target_ref, [], [])
                return (None, [], [])

            mocks["istat"].resolve_municipality.side_effect = _resolve_side_effect
            mocks["agcom"].get_municipality_stats.return_value = AgcomMunicipalStats(
                status="ok",
                ftth_coverage_desi_pct=65.0,
            )
            mocks["connetti"].get_municipality_stats.return_value = (
                ConnettiMunicipalStats(
                    status="ok",
                    procom_2021=expected_padded,
                    assigned_operator="Open Fiber",
                    civici_total=250,
                    civici_connessi=200,
                ),
                expected_padded.lstrip("0"),
            )
            mocks["bul"].get_municipality_stats.return_value = BulMunicipalStats(
                status="ok",
                fiber_status="terminato",
            )

            resp = await service.get_municipality_coverage(historic_input)
            assert resp.status == "ok"
            assert resp.municipality is not None
            assert resp.municipality.codice_istat == target_code
            assert resp.municipality.comune == expected_name
            assert any(
                expected_padded in c and target_code in c and expected_name in c
                for c in resp.caveats
            )
            mocks["connetti"].resolve_historic_code.assert_not_awaited()
        finally:
            await service.aclose()

    async def test_r5d9_historic_cross_region_code_lookup_error_degrades_to_not_found(
        self,
        tmp_path: Any,
    ) -> None:
        """R5D-9: exception during historic cross-region target resolution degrades cleanly."""
        service, mocks = _make_fake_service(tmp_path)
        try:

            async def _resolve_side_effect(
                code: str, _provincia: str | None = None
            ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate], list[str]]:
                if code == "099030":
                    raise RuntimeError("ISTAT lookup failed")
                return (None, [], [])

            mocks["istat"].resolve_municipality.side_effect = _resolve_side_effect
            resp = await service.get_municipality_coverage("041033")
            assert resp.status == "not_found"
            assert resp.municipality is None
        finally:
            await service.aclose()
