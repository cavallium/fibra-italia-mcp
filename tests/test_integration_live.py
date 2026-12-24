"""Opt-in live integration tests against real Italian institutional & commercial endpoints.

Run explicitly with:
    RUN_LIVE_TESTS=1 uv run pytest -m live -v
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.server import FibraItaliaService

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def live_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("fibra_italia_live_cache")


@pytest_asyncio.fixture
async def live_service(live_cache_dir: Path) -> AsyncIterator[FibraItaliaService]:
    service = FibraItaliaService(
        disk_cache=DiskCache(live_cache_dir),
        institutional_only=False,
    )
    try:
        yield service
    finally:
        await service.aclose()


class TestLiveCivicCoverage:
    async def test_milano_via_torino_2_dual_wholesaler_ftth(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.check_address_fiber(
            comune="Milano",
            indirizzo="Via Torino",
            civico="2",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.municipality is not None
        assert resp.municipality.codice_istat == "015146"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "yes"
        assert resp.verdict.real_sellable_ftth is True
        assert resp.verdict.max_download_mbps is not None
        assert resp.verdict.max_download_mbps >= 1000.0
        assert "FiberCop" in resp.verdict.wholesalers
        assert "Open Fiber" in resp.verdict.wholesalers

    async def test_roma_via_del_corso_100_fibercop_ftth(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.check_address_fiber(
            comune="Roma",
            indirizzo="Via del Corso",
            civico="100",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "yes"
        assert resp.verdict.real_sellable_ftth is True
        assert "FiberCop" in resp.verdict.wholesalers

    async def test_zogno_via_roma_1_fttc_only(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.check_address_fiber(
            comune="Zogno",
            indirizzo="Via Roma",
            civico="1",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.real_sellable_ftth is False
        assert resp.verdict.best_technology == "FTTC"

    async def test_zogno_via_ripa_1_pnrr_open_fiber_ftth(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.check_address_fiber(
            comune="Zogno",
            indirizzo="Via Ripa",
            civico="1",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "yes"
        assert "Open Fiber" in resp.verdict.wholesalers
        pnrr = resp.sources["connetti_pnrr_1g"]
        assert pnrr.status == "ok"
        assert pnrr.ftth_status == "available"


class TestLiveMunicipalCoverage:
    async def test_milano_municipal_coverage(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.get_municipality_coverage(comune="Milano")
        assert resp.status == "ok"
        assert resp.municipality is not None
        assert resp.municipality.codice_istat == "015146"
        assert resp.agcom is not None
        assert resp.agcom.status == "ok"
        assert resp.agcom.ftth_coverage_desi_pct is not None
        assert resp.agcom.ftth_coverage_desi_pct >= 90.0

    async def test_zogno_municipal_agcom_connetti_bul(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        resp = await live_service.get_municipality_coverage(comune="Zogno")
        assert resp.status == "ok"
        assert resp.municipality is not None
        assert resp.municipality.comune == "Zogno"
        assert resp.agcom is not None
        assert resp.agcom.status == "ok"
        assert resp.agcom.ftth_coverage_desi_pct is not None
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.assigned_operator is not None
        assert resp.bul is not None
        assert resp.bul.status == "ok"
        assert resp.bul.fiber_status is not None

    async def test_olbia_name_and_historic_code_090047_cross_join(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        by_name = await live_service.get_municipality_coverage(comune="Olbia")
        by_historic = await live_service.get_municipality_coverage(comune="090047")

        for label, resp in (("name", by_name), ("historic", by_historic)):
            assert resp.status == "ok", f"{label}: {resp.model_dump()}"
            assert resp.municipality is not None
            assert resp.municipality.comune == "Olbia"
            assert resp.municipality.regione == "Sardegna"
            assert resp.agcom is not None
            assert resp.agcom.status == "ok", f"{label} agcom: {resp.agcom}"
            assert resp.agcom.ftth_coverage_desi_pct is not None
            assert resp.connetti is not None
            assert resp.connetti.status == "ok", f"{label} connetti: {resp.connetti}"
            assert resp.connetti.procom_2021 == "090047"

        assert by_name.municipality is not None
        assert by_historic.municipality is not None
        assert by_name.municipality.codice_istat == by_historic.municipality.codice_istat
        assert by_name.municipality.codice_istat != "090047"
        assert any("090047" in c for c in by_historic.caveats)
