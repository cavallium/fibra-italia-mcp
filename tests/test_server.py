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
                data_date="05/10/2026",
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
                    "Municipality 'Mestre' was not found in ISTAT anagrafica. "
                    "If this is a frazione or locality, pass the parent administrative comune name."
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

            async def _slow_agcom(*args: Any, **kwargs: Any) -> CivicSourceResult:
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
            mocks["istat"].resolve_by_name_and_region.assert_awaited_once_with(
                "Olbia", "Sardegna"
            )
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
                return name
            except asyncio.CancelledError:
                cancelled_flags[name] = True
                raise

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
