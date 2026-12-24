"""Opt-in live integration tests against real Italian institutional & commercial endpoints.

Run explicitly with:
    RUN_LIVE_TESTS=1 uv run pytest -m live -v
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.server import FibraItaliaService

pytestmark = pytest.mark.live
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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

    async def test_milano_via_palermo_10_pianeta_fibra_does_not_override_fibercop_ftth(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R2D-4: Aruba IsOnPianetaFibra must not override AGCOM FiberCop FTTH to 'no'."""
        resp = await live_service.check_address_fiber(
            comune="Milano",
            indirizzo="Via Palermo",
            civico="10",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "yes"
        assert "FiberCop" in resp.verdict.wholesalers
        aruba = resp.sources["aruba_live"]
        assert aruba.status == "ok"
        if aruba.details.get("is_on_pianeta_fibra") is True:
            assert aruba.ftth_status == "unknown"
            assert any("pianeta fibra" in c.lower() for c in aruba.caveats)

    async def test_firenze_via_dei_calzaiuoli_10r_and_10_distinguished(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R2D-5 & R2B-9: preposition-stripped retry finds and distinguishes 10r vs 10."""
        resp_red = await live_service.check_address_fiber(
            comune="Firenze",
            indirizzo="Via dei Calzaiuoli",
            civico="10r",
        )
        resp_plain = await live_service.check_address_fiber(
            comune="Firenze",
            indirizzo="Via dei Calzaiuoli",
            civico="10",
        )
        assert resp_red.status == "ok", f"10r: {resp_red.model_dump()}"
        assert resp_plain.status == "ok", f"10: {resp_plain.model_dump()}"
        assert resp_red.sources["aruba_live"].status == "ok"
        assert resp_plain.sources["aruba_live"].status == "ok"
        assert resp_red.sources["agcom_visura_20m"].status == "ok"
        assert resp_plain.sources["agcom_visura_20m"].status == "ok"
        assert resp_red.sources["aruba_live"].egon_id is not None
        assert resp_plain.sources["aruba_live"].egon_id is not None
        assert resp_red.sources["aruba_live"].egon_id != resp_plain.sources["aruba_live"].egon_id

    async def test_roma_via_20_settembre_14_arabic_to_roman_retry(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R2D-5: Arabic->Roman retry matches 'VIA XX SETTEMBRE' on Aruba and AGCOM."""
        resp = await live_service.check_address_fiber(
            comune="Roma",
            indirizzo="Via 20 Settembre",
            civico="14",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.sources["aruba_live"].status == "ok"
        assert resp.sources["agcom_visura_20m"].status == "ok"

    async def test_bolzano_via_museo_43_bilingual_agcom_visura(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R2D-2 & R2B-14: bilingual Bolzano/Bozen resolves cleanly on AGCOM Visura."""
        resp = await live_service.check_address_fiber(
            comune="Bolzano",
            indirizzo="Via Museo",
            civico="43",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.sources["agcom_visura_20m"].status == "ok"

    @pytest.mark.parametrize(
        ("comune", "indirizzo"),
        [
            ("Milano", "Via Milano"),
            ("Roma", "Via Roma"),
        ],
    )
    async def test_r3d1_nonexistent_streets_do_not_false_match_unrelated_streets(
        self,
        live_service: FibraItaliaService,
        comune: str,
        indirizzo: str,
    ) -> None:
        """R3D-1: Via Milano (MI) & Via Roma (RM) must not false-match unrelated streets."""
        resp = await live_service.check_address_fiber(
            comune=comune,
            indirizzo=indirizzo,
            civico="1",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "unknown"
        assert resp.sources["aruba_live"].status == "not_found"
        assert resp.sources["agcom_visura_20m"].status == "not_found"

    async def test_r4d4_milano_corso_v_emanuele_ii_1_initial_not_roman_five(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R4D-4: 'Corso V. Emanuele II' matches FTTH without turning 'V.' into '5'."""
        resp = await live_service.check_address_fiber(
            comune="Milano",
            indirizzo="Corso V. Emanuele II",
            civico="1",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.verdict is not None
        assert resp.verdict.ftth_available == "yes"

    async def test_r5d2_montecopiolo_localita_laghi_197_bis_vs_197(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R5D-2: 'LOCALITA' LAGHI, 197, BIS' matches '197 BIS' (EGON 380600437250918), not 197."""
        resp_bis = await live_service.check_address_fiber(
            comune="Montecopiolo",
            indirizzo="LOCALITA' LAGHI",
            civico="197 BIS",
        )
        assert resp_bis.status == "ok", f"197 BIS: {resp_bis.model_dump()}"
        pnrr_bis = resp_bis.sources["connetti_pnrr_1g"]
        assert pnrr_bis.status == "ok"
        assert pnrr_bis.egon_id == "380600437250918"

        resp_plain = await live_service.check_address_fiber(
            comune="Montecopiolo",
            indirizzo="LOCALITA' LAGHI",
            civico="197",
        )
        assert resp_plain.status == "ok", f"197: {resp_plain.model_dump()}"
        pnrr_plain = resp_plain.sources["connetti_pnrr_1g"]
        assert pnrr_plain.status == "not_found"

    async def test_r5d3_roma_piazza_ss_apostoli_50_aruba_and_agcom_ok(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R5D-3: 'Piazza SS. Apostoli' resolves on both Aruba live and AGCOM Visura 20m."""
        resp = await live_service.check_address_fiber(
            comune="Roma",
            indirizzo="Piazza SS. Apostoli",
            civico="50",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.sources["aruba_live"].status == "ok"
        assert resp.sources["agcom_visura_20m"].status == "ok"

    async def test_r5d3_firenze_piazza_ss_annunziata_1_aruba_and_agcom_ok(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R5D-3: 'Piazza SS. Annunziata' resolves on both Aruba live and AGCOM Visura 20m."""
        resp = await live_service.check_address_fiber(
            comune="Firenze",
            indirizzo="Piazza SS. Annunziata",
            civico="1",
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.sources["aruba_live"].status == "ok"
        assert resp.sources["agcom_visura_20m"].status == "ok"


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
        assert resp.agcom.postal_addresses is not None
        assert resp.agcom.postal_addresses > 0
        assert resp.agcom.ftth_postal_addresses is not None
        assert resp.agcom.ftth_postal_addresses > 0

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

    async def test_laquila_municipal_coverage_bul_dates_populated(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R2D-1: BUL timeline/operability dates are populated for L'Aquila."""
        resp = await live_service.get_municipality_coverage(comune="L'Aquila")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.bul is not None
        assert resp.bul.status == "ok"
        assert resp.bul.fiber_operability_date is not None or resp.bul.fiber_plan_end is not None

    @pytest.mark.parametrize("comune", ["Reggio Emilia", "Reggio Calabria", "San Remo"])
    async def test_r3d3_common_italian_city_aliases_resolve_cleanly(
        self,
        live_service: FibraItaliaService,
        comune: str,
    ) -> None:
        """R3D-3: common city aliases resolve in ISTAT and return AGCOM coverage."""
        resp = await live_service.get_municipality_coverage(comune=comune)
        assert resp.status == "ok", f"{comune}: {resp.model_dump()}"
        assert resp.municipality is not None
        assert resp.agcom is not None
        assert resp.agcom.status == "ok"
        assert resp.agcom.ftth_coverage_desi_pct is not None

    async def test_r3d4_catanzaro_multi_lot_5_and_11_fibercop(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R3D-4: Calabria Catanzaro preserves multi-lot '5 & 11' and FiberCop operator."""
        resp = await live_service.get_municipality_coverage(
            comune="Catanzaro",
            include_bul_details=False,
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.lot_id == "5 & 11"
        assert resp.connetti.assigned_operator == "FiberCop"

    async def test_r3d5_san_teodoro_me_uses_sicilia_open_fiber_not_sardegna(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R3D-5: San Teodoro (ME) trusts ISTAT Sicilia region (Open Fiber), not Sardegna."""
        resp = await live_service.get_municipality_coverage(
            comune="San Teodoro",
            provincia="ME",
            include_bul_details=False,
        )
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.municipality is not None
        assert resp.municipality.sigla_provincia == "ME"
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.assigned_operator == "Open Fiber"

    async def test_r3d2_aosta_bul_dates_are_normalized_iso_yyyy_mm_dd(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R3D-2: Aosta BUL dates are ISO YYYY-MM-DD with no raw .NET timestamps."""
        resp = await live_service.get_municipality_coverage(comune="Aosta")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.bul is not None
        assert resp.bul.status == "ok"
        date_fields = [
            resp.bul.fiber_plan_start,
            resp.bul.fiber_plan_end,
            resp.bul.fiber_actual_start,
            resp.bul.fiber_actual_end,
            resp.bul.fiber_operability_date,
            resp.bul.wireless_plan_start,
            resp.bul.wireless_plan_end,
            resp.bul.wireless_actual_start,
            resp.bul.wireless_actual_end,
            resp.bul.wireless_operability_date,
        ]
        populated = [d for d in date_fields if d is not None]
        assert populated, f"Expected at least one BUL date for Aosta: {resp.bul}"
        for dt in populated:
            assert "12:00:00 AM" not in dt
            assert _ISO_DATE_RE.fullmatch(dt), f"Non-ISO BUL date: {dt!r}"

    async def test_r4d1_trento_connetti_lot_15_fibercop_without_region_mismatch(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R4D-1: P.A. Trento maps cleanly to Connetti Lot 15 FiberCop with zero region mismatch."""
        resp = await live_service.get_municipality_coverage(comune="Trento")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.lot_id == "15"
        assert resp.connetti.assigned_operator == "FiberCop"
        assert not any("conflicting with istat region" in c.lower() for c in resp.connetti.caveats)

    async def test_r4d2_none_torino_not_treated_as_placeholder_none(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R4D-2: Municipality 'None' (001168, TO) resolves cleanly including BUL."""
        resp = await live_service.get_municipality_coverage(comune="None", provincia="TO")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.municipality is not None
        assert resp.municipality.codice_istat == "001168"
        assert resp.bul is not None
        assert resp.bul.status == "ok"

    async def test_r4d3_montecopiolo_historic_041033_transfer_fallback(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R4D-3: Montecopiolo retrieves active civici via historic 041033 transfer fallback."""
        resp = await live_service.get_municipality_coverage(comune="Montecopiolo")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.civici_total is not None
        assert resp.connetti.civici_total > 0

    async def test_r5d9_historic_code_041033_resolves_to_montecopiolo_with_civici(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R5D-9: historic ISTAT code 041033 resolves to Montecopiolo (099030) with PNRR civici."""
        resp = await live_service.get_municipality_coverage(comune="041033")
        assert resp.status == "ok", f"Unexpected response: {resp.model_dump()}"
        assert resp.municipality is not None
        assert resp.municipality.comune == "Montecopiolo"
        assert resp.municipality.codice_istat == "099030"
        assert resp.connetti is not None
        assert resp.connetti.status == "ok"
        assert resp.connetti.civici_total is not None
        assert resp.connetti.civici_total > 0

    async def test_r5_livo_co_vs_tn_distinct_istat_and_operators(
        self,
        live_service: FibraItaliaService,
    ) -> None:
        """R5: homonym Livo (CO) vs Livo (TN) resolve to distinct ISTAT codes & PNRR operators."""
        resp_co = await live_service.get_municipality_coverage(
            comune="Livo",
            provincia="CO",
            include_bul_details=False,
        )
        resp_tn = await live_service.get_municipality_coverage(
            comune="Livo",
            provincia="TN",
            include_bul_details=False,
        )

        assert resp_co.status == "ok", f"Livo CO: {resp_co.model_dump()}"
        assert resp_tn.status == "ok", f"Livo TN: {resp_tn.model_dump()}"
        assert resp_co.municipality is not None
        assert resp_tn.municipality is not None
        assert resp_co.municipality.codice_istat == "013130"
        assert resp_tn.municipality.codice_istat == "022106"
        assert resp_co.connetti is not None
        assert resp_tn.connetti is not None
        assert resp_co.connetti.status == "ok"
        assert resp_tn.connetti.status == "ok"
        assert resp_co.connetti.assigned_operator == "Open Fiber"
        assert resp_tn.connetti.assigned_operator == "FiberCop"
