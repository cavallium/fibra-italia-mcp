"""Unit tests for the Connetti Italia PNRR and Infratel BUL institutional adapters."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.normalization import CivicKey
from fibra_italia_mcp.sources import create_stateless_client
from fibra_italia_mcp.sources.bul import (
    BUL_CITY_URL,
    BUL_REGION_CITIES_URL,
    BUL_REGIONS_URL,
    BulClient,
)
from fibra_italia_mcp.sources.connetti import (
    CONNETTI_COMUNE_CIVICI_URL,
    CONNETTI_COMUNI_URL,
    CONNETTI_LOTTI_URL,
    ConnettiClient,
)
from tests.conftest import (
    AOSTA_REF,
    BOLZANO_REF,
    OLBIA_REF,
    ZOGNO_REF,
    age_file,
    make_municipality,
)

OLBIA_2026_REF = OLBIA_REF

SETTEVILLE_MERGED_REF = make_municipality(
    codice_istat="025075",
    comune="Setteville",
    provincia="Belluno",
    sigla_provincia="BL",
    regione="Veneto",
    codice_regione="05",
    codice_catastale="M437",
)

SAMPLE_LOTTI_CSV = (
    "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
    "13,03,Lombardia,Open Fiber S.p.A.,300000000,150000\n"
    "2,20,Sardegna,FiberCop S.p.A.,120000000,60000\n"
)

SAMPLE_COMUNI_CSV = (
    "procom2021,comune,regione,istatRegione,"
    "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
    "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
    "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
    "16246,Zogno,Lombardia,03,120,40,30,10,0,5\n"
    "90047,Olbia,Sardegna,20,300,150,50,0,0,12\n"
)

SAMPLE_ZOGNO_CIVICI_CSV = (
    "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
    "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
    "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
    "piano-italia-1-giga,U1,13,Lombardia,BG,Zogno,16246,,,VIA RIPA 1,"
    "Connesso,Esistente,2026-06-18,03,VIA RIPA 1 ZOGNO BG,Vendibile\n"
    "piano-italia-1-giga,U2,13,Lombardia,BG,Zogno,16246,,,VIA ROMA 10/A,"
    "In esecuzione,Esistente,,03,VIA ROMA 10/A ZOGNO BG,\n"
    "piano-italia-1-giga,U3,13,Lombardia,BG,Zogno,16246,,,VIA GARIBALDI 5,"
    "Annullato,Inesistente,,03,VIA GARIBALDI 5 ZOGNO BG,Annullato\n"
    "piano-scuole,S1,13,Lombardia,BG,Zogno,16246,,,VIA RIPA 1,"
    "Attivo,Esistente,2024-01-01,03,VIA RIPA 1 ZOGNO BG,\n"
)


async def test_connetti_municipal_join_and_bidirectional_sardegna(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))

        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            # Direct procom2021 match for Zogno
            zogno_stats, zogno_procom = await connetti.get_municipality_stats(ZOGNO_REF)
            assert zogno_stats.status == "ok"
            assert zogno_procom == "16246"
            assert zogno_stats.procom_2021 == "016246"
            assert zogno_stats.assigned_operator == "Open Fiber"
            assert zogno_stats.lot_id == "13"
            assert zogno_stats.civici_connessi == 120
            assert zogno_stats.civici_in_esecuzione == 40
            assert zogno_stats.civici_da_avviare == 40
            assert zogno_stats.civici_annullati == 5
            assert zogno_stats.civici_total == 200
            assert zogno_stats.completion_pct == pytest.approx(60.0)

            # Forward Sardegna 2026 (113017) -> 2021 (090047) fallback by (comune, regione)
            olbia_stats, olbia_procom = await connetti.get_municipality_stats(OLBIA_2026_REF)
            assert olbia_stats.status == "ok"
            assert olbia_procom == "90047"
            assert olbia_stats.procom_2021 == "090047"
            assert olbia_stats.assigned_operator == "FiberCop"
            assert olbia_stats.lot_id == "2"
            assert any("113017" in c and "090047" in c for c in olbia_stats.caveats)

            # Reverse historic lookup: pre-2026 090047 -> ("Olbia", "Sardegna")
            historic = await connetti.resolve_historic_code("090047")
            assert historic == ("Olbia", "Sardegna")
            assert await connetti.resolve_historic_code("999999") is None

            # Post-2021 merged comune degrades gracefully to not_found
            merged_stats, merged_procom = await connetti.get_municipality_stats(
                SETTEVILLE_MERGED_REF
            )
            assert merged_stats.status == "not_found"
            assert merged_procom is None
            assert len(merged_stats.caveats) >= 1


async def test_connetti_civic_matching_vendibile_planned_annullato_and_color_guard(
    tmp_path: Path,
) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=SAMPLE_ZOGNO_CIVICI_CSV)
        )

        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            # Vendibile / Connesso
            res_avail = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            assert res_avail.status == "ok"
            assert res_avail.source == "connetti_pnrr_1g"
            assert res_avail.source_kind == "pnrr_plan"
            assert res_avail.ftth_status == "available"
            assert res_avail.best_technology == "FTTH"
            assert res_avail.wholesalers == ["Open Fiber"]
            assert res_avail.max_download_mbps == 1000.0
            assert res_avail.data_date == "2026-06-18"

            # In esecuzione (planned) with exponent 10/A
            res_plan = await connetti.check_address(ZOGNO_REF, "Via Roma", CivicKey("10", "A"))
            assert res_plan.status == "ok"
            assert res_plan.ftth_status == "planned"
            assert res_plan.best_technology == "UNKNOWN"
            assert res_plan.wholesalers == []
            assert res_plan.planned_operator == "Open Fiber"

            # Plain "10" must NOT match "10/A"
            res_plain = await connetti.check_address(ZOGNO_REF, "Via Roma", CivicKey("10"))
            assert res_plain.status == "not_found"
            assert res_plain.ftth_status == "unknown"

            # Annullato / Inesistente
            res_canc = await connetti.check_address(ZOGNO_REF, "Via Garibaldi", CivicKey("5"))
            assert res_canc.status == "ok"
            assert res_canc.ftth_status == "unavailable"
            assert res_canc.best_technology == "UNKNOWN"
            assert res_canc.wholesalers == []
            assert len(res_canc.caveats) >= 1


async def test_bul_direct_city_and_sardegna_regions_fallback_and_errors(tmp_path: Path) -> None:
    zogno_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 16246,
                    "pcn": {"status": "Terminato"},
                    "work_progress": {
                        "fiber": {
                            "status": "Collaudato",
                            "plan_start": "2021-01-01",
                            "plan_end": "2022-12-31",
                            "actual_start": "2021-03-15",
                            "actual_end": "2023-05-10",
                            "operability_date": "2023-06-01",
                        },
                        "wireless": {
                            "status": "In esecuzione",
                            "plan_start": "2022-01-01",
                            "plan_end": "2024-06-30",
                        },
                    },
                },
            }
        ],
    }

    olbia_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 90047,
                    "pcn": "In progettazione",
                    "work_progress": {
                        "fiber": {"status": "Terminato"},
                        "wireless": {"status": "Collaudato"},
                    },
                },
            }
        ],
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(
            return_value=httpx.Response(200, json=zogno_geojson)
        )
        # Olbia 2026 code 113017 -> 404 -> fallback via /regions + /region/20/cities -> 90047
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"id": 3, "name": "Lombardia"},
                    {"id": 20, "name": "Sardegna"},
                    {"id": 5, "name": "Veneto"},
                ],
            )
        )
        mock.get(BUL_REGION_CITIES_URL.format(region_id="20")).mock(
            return_value=httpx.Response(
                200,
                json=[{"city_id": 90047, "name": "Olbia"}],
            )
        )
        mock.get(BUL_CITY_URL.format(city_id="90047")).mock(
            return_value=httpx.Response(200, json=olbia_geojson)
        )
        # Setteville merged comune -> 404 + not in Veneto cities -> not_found
        mock.get(BUL_CITY_URL.format(city_id="25075")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="5")).mock(
            return_value=httpx.Response(200, json=[{"city_id": 25006, "name": "Belluno"}])
        )

        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path))

            z_stats = await bul.get_municipality_stats(ZOGNO_REF)
            assert z_stats.status == "ok"
            assert z_stats.bul_city_id == "16246"
            assert z_stats.fiber_status == "Collaudato"
            assert z_stats.fiber_actual_start == "2021-03-15"
            assert z_stats.fiber_operability_date == "2023-06-01"
            assert z_stats.wireless_status == "In esecuzione"
            assert z_stats.pcn_status == "Terminato"

            o_stats = await bul.get_municipality_stats(OLBIA_2026_REF)
            assert o_stats.status == "ok"
            assert o_stats.bul_city_id == "90047"
            assert o_stats.fiber_status == "Terminato"
            assert o_stats.pcn_status == "In progettazione"
            assert any("90047" in c for c in o_stats.caveats)

            m_stats = await bul.get_municipality_stats(SETTEVILLE_MERGED_REF)
            assert m_stats.status == "not_found"


async def test_bul_http_500_degrades_to_error(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(return_value=httpx.Response(500))
        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path))
            stats = await bul.get_municipality_stats(ZOGNO_REF)

    assert stats.status == "error"
    assert stats.error is not None


async def test_connetti_per_comune_404_is_not_found_and_500_is_error(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(404)
        )
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="90047")).mock(
            return_value=httpx.Response(500)
        )

        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))
            res_404 = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            res_500 = await connetti.check_address(OLBIA_2026_REF, "Corso Umberto", CivicKey("1"))

    assert res_404.status == "not_found"
    assert res_404.ftth_status == "unknown"
    assert res_500.status == "error"
    assert res_500.error is not None


async def test_bul_empty_200_body_triggers_region_fallback(tmp_path: Path) -> None:
    """Regression: live BUL /city/{id} returns HTTP 200 with empty body for 2026 Sardegna IDs."""
    olbia_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 104017,
                    "city_name": "Olbia",
                    "work_progress": {
                        "fiber": {"status": "terminato"},
                        "wireless": {"status": "terminato"},
                    },
                    "pcn": None,
                },
            }
        ],
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(
            return_value=httpx.Response(200, text="")
        )
        mock.get(BUL_REGIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json=[{"region_id": 20, "region_name": "Sardegna"}],
            )
        )
        mock.get(BUL_REGION_CITIES_URL.format(region_id="20")).mock(
            return_value=httpx.Response(
                200,
                json=[{"city_id": 104017, "city_name": "Olbia"}],
            )
        )
        mock.get(BUL_CITY_URL.format(city_id="104017")).mock(
            return_value=httpx.Response(200, json=olbia_geojson)
        )

        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path))
            stats = await bul.get_municipality_stats(OLBIA_2026_REF)

    assert stats.status == "ok"
    assert stats.bul_city_id == "104017"
    assert stats.fiber_status == "terminato"
    assert any("104017" in c for c in stats.caveats)


async def test_connetti_invalid_csv_does_not_poison_cache_and_triggers_stale_if_error(
    tmp_path: Path,
) -> None:
    """CR-2: corrupt/HTML responses for comuni, lotti, and per-comune CSV preserve stale cache."""
    cache = DiskCache(tmp_path)
    comuni_path = cache.put("connetti_comuni.csv", SAMPLE_COMUNI_CSV.encode("utf-8"))
    lotti_path = cache.put("connetti_lotti_1g.csv", SAMPLE_LOTTI_CSV.encode("utf-8"))
    civici_path = cache.put("connetti_comune_16246.csv", SAMPLE_ZOGNO_CIVICI_CSV.encode("utf-8"))

    for p in (comuni_path, lotti_path, civici_path):
        age_file(p, 48 * 3600)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(
            return_value=httpx.Response(200, text="<html>Gateway Error</html>")
        )
        mock.get(CONNETTI_LOTTI_URL).mock(
            return_value=httpx.Response(200, text="col_a,col_b\n1,2\n")
        )
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text="<html>Maintenance</html>")
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, cache)
            res = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))

    assert res.status == "ok"
    assert res.ftth_status == "available"
    assert res.wholesalers == ["Open Fiber"]
    assert any("stale" in c.lower() for c in res.caveats)
    assert comuni_path.read_bytes() == SAMPLE_COMUNI_CSV.encode("utf-8")
    assert lotti_path.read_bytes() == SAMPLE_LOTTI_CSV.encode("utf-8")
    assert civici_path.read_bytes() == SAMPLE_ZOGNO_CIVICI_CSV.encode("utf-8")


async def test_bul_invalid_json_or_empty_body_does_not_poison_cache_and_uses_stale_if_error(
    tmp_path: Path,
) -> None:
    """CR-2: HTML error page or empty 200 body does not overwrite valid stale BUL cache."""
    zogno_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 16246,
                    "pcn": {"status": "Terminato"},
                    "work_progress": {"fiber": {"status": "Collaudato"}},
                },
            }
        ],
    }
    valid_bytes = json.dumps(zogno_geojson).encode("utf-8")
    cache = DiskCache(tmp_path)
    city_path = cache.put("bul_city_16246.json", valid_bytes)
    age_file(city_path, 48 * 3600)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(
            side_effect=[
                httpx.Response(200, text="<html>Error 503</html>"),
                httpx.Response(200, text=""),
            ]
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, cache)
            stats_html = await bul.get_municipality_stats(ZOGNO_REF)
            stats_empty = await bul.get_municipality_stats(ZOGNO_REF)

    assert stats_html.status == "ok"
    assert stats_html.fiber_status == "Collaudato"
    assert any("stale" in c.lower() for c in stats_html.caveats)

    assert stats_empty.status == "ok"
    assert stats_empty.fiber_status == "Collaudato"
    assert any("stale" in c.lower() for c in stats_empty.caveats)
    assert city_path.read_bytes() == valid_bytes


async def test_connetti_attivo_available_priority_ranking_and_indirizzo_full_fallback(
    tmp_path: Path,
) -> None:
    """R2B-7, R2B-8, R2C-3, R2D-8: Attivo==available, strict priority, indirizzoFull, date, egon."""
    civici_csv = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        # Attivo row with US M/D/YY date and 15-digit EGON-like codiceUnivoco
        "piano-italia-1-giga,150162460000123,13,Lombardia,BG,Zogno,16246,,,VIA ATTIVA 4,"
        "Attivo,Esistente,6/18/26,03,VIA ATTIVA 4 ZOGNO BG,\n"
        # Duplicate rows: Annullato, Connesso, Vendibile, In esecuzione -> Vendibile (4) MUST win!
        "piano-italia-1-giga,U_CANC,13,Lombardia,BG,Zogno,16246,,,VIA DUP 7,"
        "Annullato,Inesistente,,03,VIA DUP 7 ZOGNO BG,Annullato\n"
        "piano-italia-1-giga,U_CONN,13,Lombardia,BG,Zogno,16246,,,VIA DUP 7,"
        "Connesso,Esistente,6/10/26,03,VIA DUP 7 ZOGNO BG,\n"
        "piano-italia-1-giga,U_VEND,13,Lombardia,BG,Zogno,16246,,,VIA DUP 7,"
        "Connesso,Esistente,6/18/26,03,VIA DUP 7 ZOGNO BG,Vendibile\n"
        "piano-italia-1-giga,U_PLAN,13,Lombardia,BG,Zogno,16246,,,VIA DUP 7,"
        "In esecuzione,Esistente,,03,VIA DUP 7 ZOGNO BG,\n"
        # indirizzo empty -> fallback to indirizzoFull with trailing CAP + comune + sigla
        "piano-italia-1-giga,150162460000999,13,Lombardia,BG,Zogno,16246,,,,Connesso,"
        "Esistente,6/19/26,03,VIA FULL 12/A 24019 ZOGNO BG,Vendibile\n"
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=civici_csv)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            res_attivo = await connetti.check_address(ZOGNO_REF, "Via Attiva", CivicKey("4"))
            assert res_attivo.status == "ok"
            assert res_attivo.ftth_status == "available"
            assert res_attivo.best_technology == "FTTH"
            assert res_attivo.wholesalers == ["Open Fiber"]
            assert res_attivo.data_date == "2026-06-18"
            assert res_attivo.egon_id == "150162460000123"

            res_dup = await connetti.check_address(ZOGNO_REF, "Via Dup", CivicKey("7"))
            assert res_dup.status == "ok"
            assert res_dup.details["codice_univoco"] == "U_VEND"
            assert res_dup.details["stato_operativo_1g"] == "Vendibile"
            assert res_dup.egon_id is None  # non-numeric / short codice_univoco

            res_full = await connetti.check_address(ZOGNO_REF, "Via Full", CivicKey("12", "A"))
            assert res_full.status == "ok"
            assert res_full.ftth_status == "available"
            assert res_full.egon_id == "150162460000999"
            assert res_full.data_date == "2026-06-19"


async def test_connetti_multi_region_lotti_pa_bolzano_trento_zero_civici_and_403(
    tmp_path: Path,
) -> None:
    """R2B-11: multi-region lotti, P.A. Bolzano vs Trento, 0-civici short-circuit, S3 403."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "5,04,P.A. Bolzano,FiberCop S.p.A.,50000000,10000\n"
        "6,04,P.A. Trento,Open Fiber S.p.A.,60000000,12000\n"
        '7,"01,02","Piemonte, Valle d\'Aosta",FiberCop S.p.A.,100000000,20000\n'
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "21008,Bolzano,Trentino-Alto Adige,04,0,0,0,0,0,0\n"
        "22205,Trento,Trentino-Alto Adige,04,10,5,0,0,0,0\n"
        "7003,Aosta,Valle d'Aosta,02,5,0,0,0,0,0\n"
    )
    bolzano_ref = BOLZANO_REF.model_copy(update={"comune": "Bolzano"})
    trento_ref = make_municipality(
        codice_istat="022205",
        comune="Trento",
        provincia="Trento",
        sigla_provincia="TN",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="L378",
    )
    aosta_ref = AOSTA_REF
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        # Only Trento (22205) should be fetched -> 403 AccessDenied -> not_found!
        # Bolzano has 0 civici & 0 annullati -> MUST short-circuit without HTTP fetch!
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="22205")).mock(
            return_value=httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            bz_stats, _ = await connetti.get_municipality_stats(bolzano_ref)
            assert bz_stats.assigned_operator == "FiberCop"
            assert bz_stats.lot_id == "5"

            tn_stats, _ = await connetti.get_municipality_stats(trento_ref)
            assert tn_stats.assigned_operator == "Open Fiber"
            assert tn_stats.lot_id == "6"

            ao_stats, _ = await connetti.get_municipality_stats(aosta_ref)
            assert ao_stats.assigned_operator == "FiberCop"
            assert ao_stats.lot_id == "7"

            # Zero PNRR civici -> short-circuit to not_found with zero HTTP call
            bz_civic = await connetti.check_address(bolzano_ref, "Via Museo", CivicKey("43"))
            assert bz_civic.status == "not_found"

            # S3 403 -> not_found (not error)
            tn_civic = await connetti.check_address(trento_ref, "Via Roma", CivicKey("1"))
            assert tn_civic.status == "not_found"


async def test_bul_live_dotnet_dates_and_malformed_work_progress(tmp_path: Path) -> None:
    """R3D-2 & R2B-4: parse live US .NET month-first BUL dates under work_progress.*.dates."""
    live_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 16246,
                    "pcn": {"label": "Terminato"},
                    "work_progress": {
                        "fiber": {
                            "status": {"label": "Collaudato"},
                            "dates": {
                                "data_prevista_avvio_lavori": "1/1/2021 12:00:00 AM",
                                "data_prevista_chiusura_lavori": "12/31/2022 12:00:00 AM",
                                "data_apertura_cantiere": "1/19/2024 12:00:00 AM",
                                "data_chiusura_cantiere": "7/6/2023 12:00:00 AM",
                                "data_prevista_operativita": "6/1/2023 12:00:00 AM",
                            },
                        },
                        "wireless": {
                            "status": "In esecuzione",
                            "dates": {
                                "data_prevista_avvio_lavori": "2022-01-01",
                                "data_prevista_chiusura_lavori": "30/06/2024",
                                "data_effettiva_avvio_lavori": "2/5/2022 12:00:00 AM",
                                "data_effettiva_chiusura_lavori": "-",
                                "data_operativita": "9/1/2024 12:00:00 AM",
                            },
                        },
                    },
                },
            }
        ],
    }
    malformed_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 16246,
                    "pcn": True,
                    "work_progress": ["not", "a", "dict"],
                },
            }
        ],
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(
            return_value=httpx.Response(200, json=live_geojson)
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path / "live"))
            stats = await bul.get_municipality_stats(ZOGNO_REF)

    assert stats.status == "ok"
    assert stats.fiber_status == "Collaudato"
    assert stats.fiber_plan_start == "2021-01-01"
    assert stats.fiber_plan_end == "2022-12-31"
    assert stats.fiber_actual_start == "2024-01-19"
    assert stats.fiber_actual_end == "2023-07-06"
    assert stats.fiber_operability_date == "2023-06-01"
    assert stats.wireless_plan_start == "2022-01-01"
    assert stats.wireless_plan_end == "2024-06-30"
    assert stats.wireless_actual_start == "2022-02-05"
    assert stats.wireless_actual_end is None
    assert stats.wireless_operability_date == "2024-09-01"
    assert stats.pcn_status == "Terminato"

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(
            return_value=httpx.Response(200, json=malformed_geojson)
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path / "malformed"))
            bad_stats = await bul.get_municipality_stats(ZOGNO_REF)

    assert bad_stats.status == "ok"
    assert bad_stats.fiber_status is None
    assert bad_stats.pcn_status is None


async def test_bul_bilingual_region_aliases_and_cached_alias_fallback_on_503(
    tmp_path: Path,
) -> None:
    """R2B-14 & R2B-15: bilingual names, region aliases, cached city_id fallback on 503."""
    bolzano_ref = BOLZANO_REF.model_copy(update={"comune": "Bolzano"})
    bz_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "city_id": 210089,
                    "work_progress": {"fiber": {"status": "Terminato"}},
                },
            }
        ],
    }
    cache = DiskCache(tmp_path)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="21008")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"id": 41, "name": "Provincia Autonoma di Bolzano"},
                    {"id": 42, "name": "Provincia Autonoma di Trento"},
                    {"id": 2, "name": "Val d'Aosta"},
                ],
            )
        )
        mock.get(BUL_REGION_CITIES_URL.format(region_id="41")).mock(
            return_value=httpx.Response(
                200,
                json=[{"city_id": 210089, "name": "Bolzano/Bozen"}],
            )
        )
        mock.get(BUL_CITY_URL.format(city_id="210089")).mock(
            return_value=httpx.Response(200, json=bz_geojson)
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, cache)
            s1 = await bul.get_municipality_stats(bolzano_ref)
            assert s1.status == "ok"
            assert s1.bul_city_id == "210089"

    # Fresh BulClient with disk-cached regions/cities: primary_id 503s -> falls back to cached dir!
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="21008")).mock(return_value=httpx.Response(503))
        async with create_stateless_client() as client:
            bul2 = BulClient(client, cache)
            s2 = await bul2.get_municipality_stats(bolzano_ref)
            assert s2.status == "ok"
            assert s2.bul_city_id == "210089"


async def test_connetti_no_double_parse_and_warm_skip_disk_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2B-12: cold fetch parses comuni/lotti once; warm calls skip DiskCache.get & re-parse."""
    from fibra_italia_mcp.sources import connetti as connetti_mod

    comuni_parses = 0
    lotti_parses = 0
    orig_comuni = connetti_mod._parse_comuni_csv
    orig_lotti = connetti_mod._parse_lotti_csv

    def _cnt_comuni(data: bytes) -> object:
        nonlocal comuni_parses
        comuni_parses += 1
        return orig_comuni(data)

    def _cnt_lotti(data: bytes) -> object:
        nonlocal lotti_parses
        lotti_parses += 1
        return orig_lotti(data)

    monkeypatch.setattr(connetti_mod, "_parse_comuni_csv", _cnt_comuni)
    monkeypatch.setattr(connetti_mod, "_parse_lotti_csv", _cnt_lotti)

    cache = DiskCache(tmp_path)
    disk_get_calls = 0
    orig_get = cache.get

    def _cnt_get(key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        nonlocal disk_get_calls
        disk_get_calls += 1
        return orig_get(key, ttl_seconds)

    monkeypatch.setattr(cache, "get", _cnt_get)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=SAMPLE_ZOGNO_CIVICI_CSV)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, cache)
            r1 = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            assert r1.status == "ok"
            assert comuni_parses == 1
            assert lotti_parses == 1

            reads_after_cold = disk_get_calls
            r2 = await connetti.check_address(ZOGNO_REF, "Via Roma", CivicKey("10", "A"))
            assert r2.status == "ok"
            assert disk_get_calls == reads_after_cold
            assert comuni_parses == 1
            assert lotti_parses == 1


async def test_r2cr1_non_taa_municipalities_with_bolzano_or_trento_in_name_get_own_region_lot(
    tmp_path: Path,
) -> None:
    """R2-CR1: Bolzano Vicentino, Bolzano Novarese, Trentola Ducenta must NOT match P.A. BZ/TN."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "5,04,P.A. Bolzano,FiberCop S.p.A.,50000000,10000\n"
        "6,04,P.A. Trento,Open Fiber S.p.A.,60000000,12000\n"
        "9,05,Veneto,Open Fiber S.p.A.,180000000,80000\n"
        '7,"01,02","Piemonte, Valle d\'Aosta",Open Fiber S.p.A.,100000000,20000\n'
        "14,15,Campania,Open Fiber S.p.A.,250000000,120000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "24013,Bolzano Vicentino,Veneto,05,10,5,0,0,0,0\n"
        "3022,Bolzano Novarese,Piemonte,01,8,2,0,0,0,0\n"
        "61094,Trentola Ducenta,Campania,15,20,10,0,0,0,0\n"
    )
    bolzano_vicentino_ref = make_municipality(
        codice_istat="024013",
        comune="Bolzano Vicentino",
        provincia="Vicenza",
        sigla_provincia="VI",
        regione="Veneto",
        codice_regione="05",
        codice_catastale="A954",
    )
    bolzano_novarese_ref = make_municipality(
        codice_istat="003022",
        comune="Bolzano Novarese",
        provincia="Novara",
        sigla_provincia="NO",
        regione="Piemonte",
        codice_regione="01",
        codice_catastale="A953",
    )
    trentola_ducenta_ref = make_municipality(
        codice_istat="061094",
        comune="Trentola Ducenta",
        provincia="Caserta",
        sigla_provincia="CE",
        regione="Campania",
        codice_regione="15",
        codice_catastale="L379",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            bv_stats, _ = await connetti.get_municipality_stats(bolzano_vicentino_ref)
            assert bv_stats.status == "ok"
            assert bv_stats.lot_id == "9"
            assert bv_stats.assigned_operator == "Open Fiber"

            bn_stats, _ = await connetti.get_municipality_stats(bolzano_novarese_ref)
            assert bn_stats.status == "ok"
            assert bn_stats.lot_id == "7"
            assert bn_stats.assigned_operator == "Open Fiber"

            td_stats, _ = await connetti.get_municipality_stats(trentola_ducenta_ref)
            assert td_stats.status == "ok"
            assert td_stats.lot_id == "14"
            assert td_stats.assigned_operator == "Open Fiber"


async def test_r2cr2_connetti_street_match_score_arabic_roman_prepositions_dug_and_ranking(
    tmp_path: Path,
) -> None:
    """R2-CR2: match Arabic<->Roman & preposition-stripped streets, reject DUG mismatch, rank."""
    civici_csv = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        # Arabic <-> Roman
        "piano-italia-1-giga,U_ROMAN,13,Lombardia,BG,Zogno,16246,,,VIA XX SETTEMBRE 14,"
        "Connesso,Esistente,2026-06-18,03,VIA XX SETTEMBRE 14 ZOGNO BG,Vendibile\n"
        # Preposition-stripped
        "piano-italia-1-giga,U_PREP,13,Lombardia,BG,Zogno,16246,,,VIA CALZAIUOLI 10,"
        "In esecuzione,Esistente,,03,VIA CALZAIUOLI 10 ZOGNO BG,\n"
        # Conflicting DUG: Piazza Roma 1 must NEVER match Via Roma 1
        "piano-italia-1-giga,U_PIAZZA,13,Lombardia,BG,Zogno,16246,,,PIAZZA ROMA 1,"
        "Connesso,Esistente,2026-06-18,03,PIAZZA ROMA 1 ZOGNO BG,Vendibile\n"
        # Ranking: equal priority -> exact normalize_street wins over fuzzy match
        "piano-italia-1-giga,U_FUZZY_EQ,13,Lombardia,BG,Zogno,16246,,,VIA CALZAIUOLI 20,"
        "Connesso,Esistente,2026-06-10,03,VIA CALZAIUOLI 20 ZOGNO BG,Vendibile\n"
        "piano-italia-1-giga,U_EXACT_EQ,13,Lombardia,BG,Zogno,16246,,,VIA DEI CALZAIUOLI 20,"
        "Connesso,Esistente,2026-06-12,03,VIA DEI CALZAIUOLI 20 ZOGNO BG,Vendibile\n"
        # Ranking: higher PNRR priority (Vendibile) still beats lower priority (In esecuzione)
        "piano-italia-1-giga,U_EXACT_LOW,13,Lombardia,BG,Zogno,16246,,,VIA DEI CALZAIUOLI 30,"
        "In esecuzione,Esistente,,03,VIA DEI CALZAIUOLI 30 ZOGNO BG,\n"
        "piano-italia-1-giga,U_FUZZY_HIGH,13,Lombardia,BG,Zogno,16246,,,VIA CALZAIUOLI 30,"
        "Connesso,Esistente,2026-06-15,03,VIA CALZAIUOLI 30 ZOGNO BG,Vendibile\n"
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=civici_csv)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            res_roman = await connetti.check_address(ZOGNO_REF, "Via 20 Settembre", CivicKey("14"))
            assert res_roman.status == "ok"
            assert res_roman.ftth_status == "available"
            assert res_roman.details["codice_univoco"] == "U_ROMAN"

            res_prep = await connetti.check_address(ZOGNO_REF, "Via dei Calzaiuoli", CivicKey("10"))
            assert res_prep.status == "ok"
            assert res_prep.ftth_status == "planned"
            assert res_prep.details["codice_univoco"] == "U_PREP"

            res_dug = await connetti.check_address(ZOGNO_REF, "Via Roma", CivicKey("1"))
            assert res_dug.status == "not_found"

            res_tie = await connetti.check_address(ZOGNO_REF, "Via dei Calzaiuoli", CivicKey("20"))
            assert res_tie.status == "ok"
            assert res_tie.details["codice_univoco"] == "U_EXACT_EQ"

            res_prio = await connetti.check_address(ZOGNO_REF, "Via dei Calzaiuoli", CivicKey("30"))
            assert res_prio.status == "ok"
            assert res_prio.ftth_status == "available"
            assert res_prio.details["codice_univoco"] == "U_FUZZY_HIGH"


async def test_r3d4_connetti_calabria_multi_lot_preserved_and_constituents_indexed(
    tmp_path: Path,
) -> None:
    """R3D-4: Calabria '5 & 11' is preserved verbatim and both '5' and '11' resolve."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "5 & 11,18,Calabria,FiberCop S.p.A.,200000000,90000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "80063,Reggio di Calabria,Calabria,18,100,20,10,0,0,5\n"
    )
    civici_csv = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        "piano-italia-1-giga,U11,11,Calabria,RC,Reggio di Calabria,80063,,,CORSO GARIBALDI 1,"
        "Connesso,Esistente,2026-06-01,18,CORSO GARIBALDI 1 REGGIO DI CALABRIA RC,Vendibile\n"
    )
    rc_ref = make_municipality(
        codice_istat="080063",
        comune="Reggio di Calabria",
        provincia="Reggio Calabria",
        sigla_provincia="RC",
        regione="Calabria",
        codice_regione="18",
        codice_catastale="H224",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="80063")).mock(
            return_value=httpx.Response(200, text=civici_csv)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))
            stats, _ = await connetti.get_municipality_stats(rc_ref)
            assert stats.status == "ok"
            assert stats.lot_id == "5 & 11"
            assert stats.assigned_operator == "FiberCop"

            # Constituent lot "11" in per-comune CSV must also resolve directly to FiberCop
            civic = await connetti.check_address(rc_ref, "Corso Garibaldi", CivicKey("1"))
            assert civic.status == "ok"
            assert civic.wholesalers == ["FiberCop"]
            assert civic.details["lotto"] == "11"


async def test_r3d5_connetti_mislabeled_san_teodoro_trusts_istat_and_preserves_sardegna_row(
    tmp_path: Path,
) -> None:
    """R3D-5: San Teodoro (ME, 083090) resolves Sicilia lot + caveat; Sardegna picks 090092."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "1,20,Sardegna,FiberCop S.p.A.,120000000,60000\n"
        "8,19,Sicilia,Open Fiber S.p.A.,250000000,120000\n"
    )
    # Intentionally place mislabeled 083090 AFTER valid Sardinian 090092 to test collision handling!
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "90092,SAN TEODORO,SARDEGNA,20,246,50,10,0,0,4\n"
        "83090,SAN TEODORO,SARDEGNA,20,0,0,0,0,0,0\n"
    )
    san_teodoro_me = make_municipality(
        codice_istat="083090",
        comune="San Teodoro",
        provincia="Messina",
        sigla_provincia="ME",
        regione="Sicilia",
        codice_regione="19",
        codice_catastale="I328",
    )
    san_teodoro_ot = make_municipality(
        codice_istat="113022",
        comune="San Teodoro",
        provincia="Gallura Nord-Est Sardegna",
        sigla_provincia="OT",
        regione="Sardegna",
        codice_regione="20",
        codice_catastale="I329",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            me_stats, _ = await connetti.get_municipality_stats(san_teodoro_me)
            assert me_stats.status == "ok"
            assert me_stats.lot_id == "8"
            assert me_stats.assigned_operator == "Open Fiber"
            assert any("region" in c.lower() and "083090" in c for c in me_stats.caveats)

            ot_stats, ot_procom = await connetti.get_municipality_stats(san_teodoro_ot)
            assert ot_stats.status == "ok"
            assert ot_procom == "90092"
            assert ot_stats.procom_2021 == "090092"
            assert ot_stats.civici_connessi == 246
            assert ot_stats.lot_id == "1"
            assert ot_stats.assigned_operator == "FiberCop"


async def test_r3b11_r3b14_connetti_bilingual_lotti_ambiguity_and_lotti_failure_isolation(
    tmp_path: Path,
) -> None:
    """R3B-11, R3B-14, R3B-8: bilingual '/', ambiguous istatReg, lotti 503, no _pending."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "5,04,P.A. di Bolzano,FiberCop S.p.A.,50000000,10000\n"
        "6,04,Trentino-Alto Adige/Südtirol,Open Fiber S.p.A.,60000000,12000\n"
        "13,03,Lombardia,Open Fiber S.p.A.,100000000,50000\n"
        "14,03,Lombardia,FiberCop S.p.A.,100000000,50000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "21008,Bolzano,Trentino-Alto Adige,04,10,0,0,0,0,0\n"
        "16246,Zogno,Lombardia,03,1.234,0,0,0,0,0\n"
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path / "lotti"))
            # R3B-8: no _pending_* attributes
            assert not hasattr(connetti, "_pending_comuni")
            assert not hasattr(connetti, "_pending_lotti")
            assert not hasattr(connetti, "_pending_civici")

            # 'Trentino-Alto Adige/Südtirol' must NOT overwrite 'pa bolzano'
            bz_stats, _ = await connetti.get_municipality_stats(BOLZANO_REF)
            assert bz_stats.lot_id == "5"
            assert bz_stats.assigned_operator == "FiberCop"

            # Ambiguous Lombardia (2 distinct lots for istatReg 03) must NOT pick last row
            zogno_stats, _ = await connetti.get_municipality_stats(ZOGNO_REF)
            assert zogno_stats.assigned_operator is None
            # R3B-13: Italian thousands dot "1.234" parsed as 1234
            assert zogno_stats.civici_connessi == 1234

    # R3B-14: transient lotti-1g.csv 503 does not kill comuni stats or per-comune civic lookup
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(503))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=SAMPLE_ZOGNO_CIVICI_CSV)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path / "lotti503"))
            stats, procom = await connetti.get_municipality_stats(ZOGNO_REF)
            assert stats.status == "ok"
            assert procom == "16246"
            assert stats.assigned_operator is None
            assert any("lotti" in c.lower() for c in stats.caveats)

            civic = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            assert civic.status == "ok"
            assert civic.ftth_status == "available"
            assert civic.wholesalers == []


def test_r3b12_r3b13_connetti_strip_trailing_locality_and_parse_int() -> None:
    """R3B-12 & R3B-13: accented/apostrophized comuni, safe CAP strip, Italian int & inf."""
    from fibra_italia_mcp.sources.connetti import _parse_int, _strip_trailing_locality

    assert (
        _strip_trailing_locality("VIA ROMA 10 FORLI FC", comune="Forlì", provincia_sigla="FC")
        == "VIA ROMA 10"
    )
    assert (
        _strip_trailing_locality("VIA ROMA 10 L AQUILA AQ", comune="L'Aquila", provincia_sigla="AQ")
        == "VIA ROMA 10"
    )
    assert (
        _strip_trailing_locality("VIA ROMA 10 L'AQUILA AQ", comune="L'Aquila", provincia_sigla="AQ")
        == "VIA ROMA 10"
    )
    # Must NOT strip a trailing 5-digit number when no comma/locality and no preceding civic
    assert (
        _strip_trailing_locality("VIA ROMA 12345", comune="Zogno", provincia_sigla="BG")
        == "VIA ROMA 12345"
    )
    assert (
        _strip_trailing_locality("VIA ROMA 10 24019", comune="Zogno", provincia_sigla="BG")
        == "VIA ROMA 10"
    )

    assert _parse_int("1.234") == 1234
    assert _parse_int("inf") == 0
    assert _parse_int("NaN") == 0


async def test_r3d6_r3c8_bul_pa_bolzano_trento_and_aosta_region_routing(tmp_path: Path) -> None:
    """R3D-6 & R3C-8: live BUL omits region 4 -> Bolzano routes to 4, Trento to 21, Aosta to 2."""
    live_like_regions = [
        {"id": 2, "name": "Val d'Aosta"},
        {"id": 21, "name": "Trentino-Alto Adige"},
    ]
    trento_ref = make_municipality(
        codice_istat="022205",
        comune="Trento",
        provincia="Trento",
        sigla_provincia="TN",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="L378",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_REGIONS_URL).mock(return_value=httpx.Response(200, json=live_like_regions))
        # Bolzano -> primary 21008 404 -> routes to region_id="4" (even though /regions omits 4!)
        mock.get(BUL_CITY_URL.format(city_id="21008")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="4")).mock(
            return_value=httpx.Response(200, json=[{"city_id": 210081, "name": "Bolzano/Bozen"}])
        )
        mock.get(BUL_CITY_URL.format(city_id="210081")).mock(
            return_value=httpx.Response(
                200,
                json={
                    "type": "Feature",
                    "properties": {"work_progress": {"fiber": {"status": "Terminato"}}},
                },
            )
        )
        # Trento -> primary 22205 404 -> routes to region_id="21"
        mock.get(BUL_CITY_URL.format(city_id="22205")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="21")).mock(
            return_value=httpx.Response(200, json=[{"city_id": 222051, "name": "Trento"}])
        )
        mock.get(BUL_CITY_URL.format(city_id="222051")).mock(
            return_value=httpx.Response(
                200,
                json={"properties": {"work_progress": {"fiber": {"status": "In esecuzione"}}}},
            )
        )
        # Aosta -> primary 7003 404 -> matches "Val d'Aosta" (region_id="2")
        mock.get(BUL_CITY_URL.format(city_id="7003")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="2")).mock(
            return_value=httpx.Response(200, json=[{"city_id": 70031, "name": "Aosta"}])
        )
        mock.get(BUL_CITY_URL.format(city_id="70031")).mock(
            return_value=httpx.Response(
                200,
                json={
                    "city_id": 70031,
                    "people_data": {"ui": 500},
                    "work_progress": {
                        "fiber": {"status": "Collaudato", "all_status": ["A", "B"]},
                        "wireless": {"status": "-", "all_status": []},
                    },
                },
            )
        )

        async with create_stateless_client() as client:
            bul = BulClient(client, DiskCache(tmp_path))

            bz = await bul.get_municipality_stats(BOLZANO_REF)
            assert bz.status == "ok"
            assert bz.bul_city_id == "210081"
            assert bz.fiber_status == "Terminato"

            tn = await bul.get_municipality_stats(trento_ref)
            assert tn.status == "ok"
            assert tn.bul_city_id == "222051"
            assert tn.fiber_status == "In esecuzione"

            ao = await bul.get_municipality_stats(AOSTA_REF)
            assert ao.status == "ok"
            assert ao.bul_city_id == "70031"
            assert ao.fiber_status == "Collaudato"
            assert ao.wireless_status is None
            assert ao.details["people_data"] == {"ui": 500}
            assert ao.details["fiber_all_status"] == ["A", "B"]


async def test_r3b9_bul_stale_alias_evicted_and_falls_through(tmp_path: Path) -> None:
    """R3B-9: stale cached _resolved_city_ids alias returning 404/empty is evicted & re-resolved."""
    cache = DiskCache(tmp_path)
    with respx.mock(assert_all_called=True) as mock:
        # Stale alias 90047 returns 404 -> must evict and fall through to primary 113017 -> 200!
        mock.get(BUL_CITY_URL.format(city_id="90047")).mock(return_value=httpx.Response(404))
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(
            return_value=httpx.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "properties": {
                                "city_id": 113017,
                                "work_progress": {"fiber": {"status": "Terminato"}},
                            }
                        }
                    ],
                },
            )
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, cache)
            bul._set_resolved_city_id(OLBIA_2026_REF.codice_istat, "90047")
            stats = await bul.get_municipality_stats(OLBIA_2026_REF)

    assert stats.status == "ok"
    assert stats.bul_city_id == "113017"
    assert bul._get_resolved_city_id(OLBIA_2026_REF.codice_istat) is None


def test_r3b10_bul_pcn_status_priority_nested_recursion_and_sentinels() -> None:
    """R3B-10: status/stato prioritized over name, nested dict unwrapped, sentinels -> None."""
    from fibra_italia_mcp.sources.bul import _clean_status, _clean_str, _extract_pcn_status

    assert _clean_str("-") is None
    assert _clean_str("--") is None
    assert _clean_str("N/A") is None
    assert _clean_str("na") is None
    assert _clean_str("null") is None
    assert _clean_str("None") is None

    # Must pick "status" instead of "name"
    assert _extract_pcn_status({"name": "PCN Zogno", "status": "Terminato"}) == "Terminato"
    # Recursive dict unwrapping
    assert (
        _extract_pcn_status({"name": "PCN Zogno", "status": {"label": "In collaudo"}})
        == "In collaudo"
    )
    # Sentinel in higher-priority key falls through to real status
    assert _clean_status({"status": "-", "stato": "Operativo"}) == "Operativo"
    assert _extract_pcn_status([{"status": "N/A"}, {"stato": "Attivo"}]) == "Attivo"
    assert _extract_pcn_status({"status": "N/A"}) is None


async def test_r3d7_bul_cached_region_corrupt_stale_and_bounded_alias_cache(
    tmp_path: Path,
) -> None:
    """R3D-7 & R3B-9: cached-region fallback edge cases, stale caveats, and bounded LRU aliases."""
    from fibra_italia_mcp.sources.bul import _RESOLVED_CITY_IDS_MAXSIZE

    cache = DiskCache(tmp_path)
    # Seed corrupt cached regions JSON -> primary 503 must propagate cleanly as status='error'
    cache.put("bul_regions.json", b"not-valid-json")
    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(return_value=httpx.Response(503))
        async with create_stateless_client() as client:
            bul = BulClient(client, cache)
            err_stats = await bul.get_municipality_stats(OLBIA_2026_REF)
    assert err_stats.status == "error"

    # Seed aged regions + region cities cache -> 503 on both yields stale caveats & ok stats
    cache2 = DiskCache(tmp_path / "stale_dirs")
    reg_p = cache2.put(
        "bul_regions.json",
        json.dumps({"regions": [{"id": 20, "name": "Sardegna"}]}).encode("utf-8"),
    )
    cit_p = cache2.put(
        "bul_region_20_cities.json",
        json.dumps({"cities": [{"city_id": 90047, "name": "Olbia"}]}).encode("utf-8"),
    )
    age_file(reg_p, 48 * 3600)
    age_file(cit_p, 48 * 3600)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(return_value=httpx.Response(404))
        mock.get(BUL_REGIONS_URL).mock(return_value=httpx.Response(503))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="20")).mock(
            return_value=httpx.Response(503)
        )
        mock.get(BUL_CITY_URL.format(city_id="90047")).mock(
            return_value=httpx.Response(
                200,
                json={"properties": {"work_progress": {"fiber": {"status": "Terminato"}}}},
            )
        )
        async with create_stateless_client() as client:
            bul2 = BulClient(client, cache2)
            s1 = await bul2.get_municipality_stats(OLBIA_2026_REF)
            # Second call hits cached alias 90047 directly without hitting 113017 again!
            s2 = await bul2.get_municipality_stats(OLBIA_2026_REF)

            # Bounded LRU cap enforcement on _resolved_city_ids
            for idx in range(_RESOLVED_CITY_IDS_MAXSIZE + 25):
                bul2._set_resolved_city_id(f"{idx:06d}", str(idx))
            assert len(bul2._resolved_city_ids) == _RESOLVED_CITY_IDS_MAXSIZE

    assert s1.status == "ok"
    assert s1.bul_city_id == "90047"
    assert any("regions index" in c.lower() and "stale" in c.lower() for c in s1.caveats)
    assert any("region 20 cities" in c.lower() and "stale" in c.lower() for c in s1.caveats)
    assert s2.status == "ok"
    assert s2.bul_city_id == "90047"


async def test_r3cr2_connetti_taa_pa_region_compatibility_and_cross_pa_mismatch(
    tmp_path: Path,
) -> None:
    """R3-CR2: P.A. Bolzano/Trento compatible with TAA when matching PA; cross-PA flags mismatch."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "5,04,P.A. Bolzano,FiberCop S.p.A.,50000000,10000\n"
        "6,04,P.A. Trento,Open Fiber S.p.A.,60000000,12000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,lotto,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "21008,Bolzano,P.A. Bolzano,04,5,10,0,0,0,0,0\n"
        "22205,Trento,P.A. Trento,04,6,20,0,0,0,0,0\n"
        # Mislabeled: Merano (BZ) listed under P.A. Trento with Trento's lot 6
        "21051,Merano,P.A. Trento,04,6,5,0,0,0,0,0\n"
    )
    trento_ref = make_municipality(
        codice_istat="022205",
        comune="Trento",
        provincia="Trento",
        sigla_provincia="TN",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="L378",
    )
    merano_ref = make_municipality(
        codice_istat="021051",
        comune="Merano",
        provincia="Bolzano/Bozen",
        sigla_provincia="BZ",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="F132",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            # Matching PA Bolzano -> NO region mismatch caveat
            bz_stats, _ = await connetti.get_municipality_stats(BOLZANO_REF)
            assert bz_stats.status == "ok"
            assert bz_stats.lot_id == "5"
            assert bz_stats.assigned_operator == "FiberCop"
            assert not any("conflicting with istat region" in c.lower() for c in bz_stats.caveats)

            # Matching PA Trento -> NO region mismatch caveat
            tn_stats, _ = await connetti.get_municipality_stats(trento_ref)
            assert tn_stats.status == "ok"
            assert tn_stats.lot_id == "6"
            assert tn_stats.assigned_operator == "Open Fiber"
            assert not any("conflicting with istat region" in c.lower() for c in tn_stats.caveats)

            # Cross-PA mismatch: Merano (BZ) labeled P.A. Trento -> flags mismatch & resolves lot 5
            merano_stats, _ = await connetti.get_municipality_stats(merano_ref)
            assert merano_stats.status == "ok"
            assert merano_stats.lot_id == "5"
            assert merano_stats.assigned_operator == "FiberCop"
            assert any("conflicting with istat region" in c.lower() for c in merano_stats.caveats)


def test_r3cr3_connetti_nfd_combining_marks_in_token_spans_and_locality_strip() -> None:
    """R3-CR3: NFD combining marks stay inside their token in spans & locality stripping."""
    from fibra_italia_mcp.sources.connetti import (
        _extract_normalized_token_spans,
        _strip_trailing_locality,
    )

    assert _extract_normalized_token_spans("Forli\u0300") == [(0, 6, "forli")]
    assert _extract_normalized_token_spans("Valle\u0301e") == [(0, 7, "vallee")]

    assert (
        _strip_trailing_locality(
            "VIA ROMA 10 FORLI\u0300 FC",
            comune="Forlì",
            provincia_sigla="FC",
        )
        == "VIA ROMA 10"
    )
    assert (
        _strip_trailing_locality(
            "VIA ROMA 10 VALLE\u0301E D'AOSTE AO",
            comune="Vallée d'Aoste",
            provincia_sigla="AO",
        )
        == "VIA ROMA 10"
    )


async def test_r4d1_r4d3_connetti_pa_trento_code21_and_historic_stub_transfer(
    tmp_path: Path,
) -> None:
    """R4D-1 & R4D-3: P.A. Trento code '21' compatible; 099030/099031 stub -> historic row."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "15,04,BOLZANO,FiberCop S.p.A.,32000000,19000\n"
        "15,21,TRENTO,FiberCop S.p.A.,32000000,19000\n"
        "3,11,MARCHE,FiberCop S.p.A.,73000000,280000\n"
        "9,08,EMILIA ROMAGNA,Open Fiber S.p.A.,160000000,138000\n"
        "1,20,SARDEGNA,FiberCop S.p.A.,350000000,330000\n"
        "8,19,SICILIA,Open Fiber S.p.A.,155000000,208000\n"
        "4,01,PIEMONTE,FiberCop S.p.A.,80000000,197000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "22205,TRENTO,TRENTO,21,641,0,0,0,0,369\n"
        "41033,MONTECOPIOLO,MARCHE,11,85,0,0,0,0,47\n"
        "99030,MONTECOPIOLO,EMILIA ROMAGNA,08,0,0,0,0,0,0\n"
        "41060,SASSOFELTRIO,MARCHE,11,75,0,0,0,0,37\n"
        "99031,SASSOFELTRIO,EMILIA ROMAGNA,08,0,0,0,0,0,0\n"
        "90092,SAN TEODORO,SARDEGNA,20,246,50,10,0,0,4\n"
        "83090,SAN TEODORO,SARDEGNA,20,0,0,0,0,0,0\n"
        "22165,SAMONE,TRENTO,21,30,5,0,0,0,2\n"
    )
    montecopiolo_civici_csv = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        "piano-italia-1-giga,150410330000001,3,Marche,PU,Montecopiolo,41033,,,VIA ROMA 1,"
        "Connesso,Esistente,05/06/2026,11,VIA ROMA 1 MONTECOPIOLO PU,Vendibile\n"
    )
    trento_ref = make_municipality(
        codice_istat="022205",
        comune="Trento",
        provincia="Trento",
        sigla_provincia="TN",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="L378",
    )
    montecopiolo_ref = make_municipality(
        codice_istat="099030",
        comune="Montecopiolo",
        provincia="Rimini",
        sigla_provincia="RN",
        regione="Emilia-Romagna",
        codice_regione="08",
        codice_catastale="F478",
    )
    sassofeltrio_ref = make_municipality(
        codice_istat="099031",
        comune="Sassofeltrio",
        provincia="Rimini",
        sigla_provincia="RN",
        regione="Emilia-Romagna",
        codice_regione="08",
        codice_catastale="I460",
    )
    san_teodoro_me = make_municipality(
        codice_istat="083090",
        comune="San Teodoro",
        provincia="Messina",
        sigla_provincia="ME",
        regione="Sicilia",
        codice_regione="19",
        codice_catastale="I328",
    )
    samone_to = make_municipality(
        codice_istat="001235",
        comune="Samone",
        provincia="Torino",
        sigla_provincia="TO",
        regione="Piemonte",
        codice_regione="01",
        codice_catastale="H753",
    )

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="41033")).mock(
            return_value=httpx.Response(200, text=montecopiolo_civici_csv)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            # R4D-1: P.A. Trento (code 21 in Connetti vs 04 in ISTAT) -> NO region mismatch!
            tn_stats, tn_procom = await connetti.get_municipality_stats(trento_ref)
            assert tn_stats.status == "ok"
            assert tn_procom == "22205"
            assert tn_stats.lot_id == "15"
            assert tn_stats.assigned_operator == "FiberCop"
            assert not any("conflicting with istat region" in c.lower() for c in tn_stats.caveats)

            # R4D-3: Montecopiolo 099030 stub -> resolves historic 041033 (85 active) + civic lookup
            mc_stats, mc_procom = await connetti.get_municipality_stats(montecopiolo_ref)
            assert mc_stats.status == "ok"
            assert mc_procom == "41033"
            assert mc_stats.procom_2021 == "041033"
            assert mc_stats.civici_total == 85
            assert any("041033" in c for c in mc_stats.caveats)

            mc_civic = await connetti.check_address(montecopiolo_ref, "Via Roma", CivicKey("1"))
            assert mc_civic.status == "ok"
            assert mc_civic.ftth_status == "available"
            # R4B-7: 4-digit non-AM/PM DD/MM/YYYY parses day-first -> 2026-06-05!
            assert mc_civic.data_date == "2026-06-05"

            # R4D-3: Sassofeltrio 099031 stub -> resolves historic 041060 (75 active)
            sf_stats, sf_procom = await connetti.get_municipality_stats(sassofeltrio_ref)
            assert sf_stats.status == "ok"
            assert sf_procom == "41060"
            assert sf_stats.procom_2021 == "041060"
            assert sf_stats.civici_total == 75

            # Genuine mismatch (San Teodoro ME) still flagged, NOT redirected to Sardegna 090092!
            st_stats, st_procom = await connetti.get_municipality_stats(san_teodoro_me)
            assert st_stats.status == "ok"
            assert st_procom == "83090"
            assert st_stats.civici_total == 0
            assert st_stats.lot_id == "8"
            assert any("conflicting with istat region" in c.lower() for c in st_stats.caveats)

            # Absent homonym (Samone TO) MUST NOT match Samone TN!
            sm_stats, sm_procom = await connetti.get_municipality_stats(samone_to)
            assert sm_stats.status == "not_found"
            assert sm_procom is None


async def test_r4cr2_adjacent_region_homonym_livo_never_redirects(tmp_path: Path) -> None:
    """R4-CR2: Livo (013130, CO, 0 civici) must NEVER redirect to Livo (022106, TN)."""
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "12,03,LOMBARDIA,Open Fiber S.p.A.,400000000,350000\n"
        "15,21,TRENTO,FiberCop S.p.A.,32000000,19000\n"
    )
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "13130,LIVO,LOMBARDIA,03,0,0,0,0,0,0\n"
        "22106,LIVO,TRENTO,21,42,3,0,0,0,5\n"
    )
    livo_co = make_municipality(
        codice_istat="013130",
        comune="Livo",
        provincia="Como",
        sigla_provincia="CO",
        regione="Lombardia",
        codice_regione="03",
        codice_catastale="E623",
    )
    livo_tn = make_municipality(
        codice_istat="022106",
        comune="Livo",
        provincia="Trento",
        sigla_provincia="TN",
        regione="Trentino-Alto Adige/Südtirol",
        codice_regione="04",
        codice_catastale="E624",
    )

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            co_stats, co_procom = await connetti.get_municipality_stats(livo_co)
            assert co_stats.status == "ok"
            assert co_procom == "13130"
            assert co_stats.procom_2021 == "013130"
            assert co_stats.civici_total == 0
            assert co_stats.lot_id == "12"
            assert co_stats.assigned_operator == "Open Fiber"
            assert not any("022106" in c for c in co_stats.caveats)

            tn_stats, tn_procom = await connetti.get_municipality_stats(livo_tn)
            assert tn_stats.status == "ok"
            assert tn_procom == "22106"
            assert tn_stats.procom_2021 == "022106"
            assert tn_stats.civici_total == 45
            assert tn_stats.lot_id == "15"
            assert tn_stats.assigned_operator == "FiberCop"


async def test_r4b6_r4b8_r4b12_connetti_5digit_civic_sardegna_sigle_stale_and_neg_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4B-6, R4B-8, R4B-12: 5-digit civic preserved, Sardegna sigle, duplicate rank, neg-cache."""
    from fibra_italia_mcp.cache import CachedDatasetLoader
    from fibra_italia_mcp.sources import connetti as connetti_mod
    from fibra_italia_mcp.sources.connetti import _parse_comuni_csv, _strip_trailing_locality

    # R4B-6: 5-digit civic preserved in Steps 3 & 5; Sardegna 2026 sigla strips historic SS
    assert (
        _strip_trailing_locality(
            "VIA AURELIA 10001 ZOGNO BG",
            comune="Zogno",
            provincia_sigla="BG",
        )
        == "VIA AURELIA 10001"
    )
    assert (
        _strip_trailing_locality(
            "VIA AURELIA 10001 BG",
            comune="Zogno",
            provincia_sigla="BG",
        )
        == "VIA AURELIA 10001"
    )
    assert (
        _strip_trailing_locality(
            "CORSO UMBERTO I 10 OLBIA SS",
            comune="Olbia",
            provincia_sigla="OT",
        )
        == "CORSO UMBERTO I 10"
    )

    # R4B-12: duplicate procom2021 keeps higher-ranked row instead of blindly overwriting
    dup_csv = (
        b"procom2021,comune,regione,istatRegione,"
        b"piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        b"piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        b"piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        b"16246,Zogno,Lombardia,03,120,40,30,10,0,5\n"
        b"16246,Zogno,Lombardia,03,0,0,0,0,0,0\n"
    )
    parsed_comuni = _parse_comuni_csv(dup_csv)
    assert parsed_comuni[0]["016246"]["connesso"] == 120

    # R4B-8 (stale per-comune digest reuse) + R4B-12 (403/404 negative cache + mismatch lot)
    cache = DiskCache(tmp_path)
    zogno_path = cache.put("connetti_comune_16246.csv", SAMPLE_ZOGNO_CIVICI_CSV.encode("utf-8"))
    age_file(zogno_path, 48 * 3600)

    civici_parses = 0
    orig_civici_parse = connetti_mod._parse_comune_civici_csv

    def _cnt_civici(data: bytes) -> list[dict[str, str]]:
        nonlocal civici_parses
        civici_parses += 1
        return orig_civici_parse(data)

    monkeypatch.setattr(connetti_mod, "_parse_comune_civici_csv", _cnt_civici)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            side_effect=[httpx.Response(503), httpx.Response(503)]
        )
        olbia_404_route = mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="90047")).mock(
            return_value=httpx.Response(404)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, cache)
            assert isinstance(connetti._comuni_loader, CachedDatasetLoader)
            assert isinstance(connetti._lotti_loader, CachedDatasetLoader)

            # Stale per-comune CSV parsed once even across repeated outage calls
            r1 = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            r2 = await connetti.check_address(ZOGNO_REF, "Via Roma", CivicKey("10", "A"))
            assert r1.status == "ok"
            assert r2.status == "ok"
            assert civici_parses == 1

            # 404 negative-cached: second lookup does NOT hit S3 again!
            nf1 = await connetti.check_address(OLBIA_2026_REF, "Corso Umberto", CivicKey("1"))
            nf2 = await connetti.check_address(OLBIA_2026_REF, "Corso Umberto", CivicKey("2"))
            assert nf1.status == "not_found"
            assert nf2.status == "not_found"
            assert olbia_404_route.call_count == 1

    # R4B-12: when region_mismatch is detected, civic result prefers ISTAT-resolved stats.lot_id
    mismatch_lotti = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "1,20,Sardegna,FiberCop S.p.A.,120000000,60000\n"
        "8,19,Sicilia,Open Fiber S.p.A.,250000000,120000\n"
    )
    mismatch_comuni = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "83090,SAN TEODORO,SARDEGNA,20,10,0,0,0,0,0\n"
    )
    mismatch_civici = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        "piano-italia-1-giga,150830900000001,1,Sardegna,ME,San Teodoro,83090,,,VIA ROMA 1,"
        "Connesso,Esistente,2026-06-01,20,VIA ROMA 1 SAN TEODORO ME,Vendibile\n"
    )
    san_teodoro_me = make_municipality(
        codice_istat="083090",
        comune="San Teodoro",
        provincia="Messina",
        sigla_provincia="ME",
        regione="Sicilia",
        codice_regione="19",
        codice_catastale="I328",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=mismatch_comuni))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=mismatch_lotti))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="83090")).mock(
            return_value=httpx.Response(200, text=mismatch_civici)
        )
        async with create_stateless_client() as client:
            connetti_mm = ConnettiClient(client, DiskCache(tmp_path / "mm"))
            mm_civic = await connetti_mm.check_address(san_teodoro_me, "Via Roma", CivicKey("1"))
    assert mm_civic.status == "ok"
    assert mm_civic.details["lotto"] == "8"
    assert mm_civic.wholesalers == ["Open Fiber"]


async def test_r4d2_r4b3_r4b5_r4b7_r4c2_bul_none_city_fallbacks_empty_cache_dates_and_safe_ids(
    tmp_path: Path,
) -> None:
    """R4D-2, R4B-3, R4B-5, R4B-7, R4C-2: 'None' city, fallbacks, empty JSON, safe IDs."""
    from fibra_italia_mcp.sources.bul import (
        _clean_date,
        _extract_work_dates,
        _match_city_id,
        _match_region_id,
    )

    none_city_ref = make_municipality(
        codice_istat="001168",
        comune="None",
        provincia="Torino",
        sigla_provincia="TO",
        regione="Piemonte",
        codice_regione="01",
        codice_catastale="F931",
    )

    # R4D-2: real municipality "None" (TO) MUST match in _match_city_id
    assert _match_city_id([{"city_id": 1168, "name": "None"}], none_city_ref) == "1168"
    # R4B-3: placeholder "-" / "N/A" must NOT short-circuit populated fallback name/date
    assert _match_city_id([{"city_id": 1168, "name": "-", "comune": "None"}], none_city_ref) == (
        "1168"
    )
    assert (
        _match_region_id([{"id": 1, "name": "-", "region_name": "Piemonte"}], none_city_ref) == "1"
    )

    work = _extract_work_dates(
        {
            "status": "-",
            "stato": "Collaudato",
            "dates": {
                "data_prevista_avvio_lavori": "-",
                "data_apertura_cantiere": "N/A",
            },
            "plan_start": "05/06/2026",
            "actual_start": "1/19/2024 12:00:00 AM",
        }
    )
    assert work["status"] == "Collaudato"
    # R4B-7: 4-digit non-AM/PM DD/MM/YYYY parses day-first; .NET AM/PM parses month-first
    assert work["plan_start"] == "2026-06-05"
    assert work["actual_start"] == "2024-01-19"
    assert _clean_date("05/06/2026") == "2026-06-05"
    assert _clean_date("7/6/2023 12:00:00 AM") == "2023-07-06"

    # R4C-2: reject unsafe/traversal/bool IDs from remote JSON
    assert _match_region_id([{"id": "../evil", "name": "Piemonte"}], none_city_ref) is None
    assert _match_region_id([{"id": True, "name": "Piemonte"}], none_city_ref) is None
    assert _match_city_id([{"city_id": "1168/../../x", "name": "None"}], none_city_ref) is None
    assert _match_city_id([{"city_id": True, "name": "None"}], none_city_ref) is None

    # R4B-5: empty {} / {"features": []} must NOT overwrite valid stale city cache,
    # and empty [] must NOT overwrite valid stale regions/cities list cache!
    cache = DiskCache(tmp_path)
    valid_city = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {
                        "city_id": 16246,
                        "work_progress": {"fiber": {"status": "Collaudato"}},
                    },
                }
            ],
        }
    ).encode("utf-8")
    city_p = cache.put("bul_city_16246.json", valid_city)
    age_file(city_p, 48 * 3600)

    valid_regions = json.dumps([{"id": 20, "name": "Sardegna"}]).encode("utf-8")
    reg_p = cache.put("bul_regions.json", valid_regions)
    age_file(reg_p, 48 * 3600)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(BUL_CITY_URL.format(city_id="16246")).mock(
            side_effect=[
                httpx.Response(200, json={}),
                httpx.Response(200, json={"type": "FeatureCollection", "features": []}),
            ]
        )
        mock.get(BUL_CITY_URL.format(city_id="113017")).mock(
            return_value=httpx.Response(200, json={"type": "FeatureCollection", "features": []})
        )
        mock.get(BUL_REGIONS_URL).mock(return_value=httpx.Response(200, json=[]))
        mock.get(BUL_REGION_CITIES_URL.format(region_id="20")).mock(
            return_value=httpx.Response(200, json=[{"city_id": 90047, "name": "Olbia"}])
        )
        mock.get(BUL_CITY_URL.format(city_id="90047")).mock(
            return_value=httpx.Response(
                200,
                json={"properties": {"work_progress": {"fiber": {"status": "Terminato"}}}},
            )
        )
        async with create_stateless_client() as client:
            bul = BulClient(client, cache)
            s_empty_obj = await bul.get_municipality_stats(ZOGNO_REF)
            s_empty_fc = await bul.get_municipality_stats(ZOGNO_REF)
            s_olbia = await bul.get_municipality_stats(OLBIA_2026_REF)

    assert s_empty_obj.status == "ok"
    assert s_empty_obj.fiber_status == "Collaudato"
    assert s_empty_fc.status == "ok"
    assert s_empty_fc.fiber_status == "Collaudato"
    assert city_p.read_bytes() == valid_city
    assert s_olbia.status == "ok"
    assert s_olbia.bul_city_id == "90047"
    assert reg_p.read_bytes() == valid_regions

    # R4C-2: _resolve_city_id_from_cached_regions guards against ValueError from cache.get
    bad_cache = DiskCache(tmp_path / "bad_reg")
    bad_cache.put(
        "bul_regions.json",
        json.dumps([{"id": "../bad", "name": "Sardegna"}]).encode(),
    )
    async with create_stateless_client() as client:
        bul_bad = BulClient(client, bad_cache)
        assert await bul_bad._resolve_city_id_from_cached_regions(OLBIA_2026_REF) is None


async def test_r5b1_r5b2_connetti_absent_historic_transfer_and_civic_lot_fallback(
    tmp_path: Path,
) -> None:
    """R5B-1 & R5B-2: absent 099030 resolves historic 041033 and uses Marche lot fallback."""
    # comuni.csv has ONLY historic 041033 (Montecopiolo, Marche) — 099030 stub is completely absent
    comuni_csv = (
        "procom2021,comune,regione,istatRegione,"
        "piano-italia-1-giga_connesso,piano-italia-1-giga_in-esecuzione,"
        "piano-italia-1-giga_in-progettazione,piano-italia-1-giga_da-bando,"
        "piano-italia-1-giga_attivo,piano-italia-1-giga_annullato\n"
        "41033,Montecopiolo,Marche,11,50,20,10,5,0,1\n"
    )
    lotti_csv = (
        "lotto,istatRegione,regione,operatore,valore,obiettivo\n"
        "3,11,Marche,FiberCop S.p.A.,100000000,50000\n"
        "9,08,Emilia-Romagna,Open Fiber S.p.A.,200000000,90000\n"
    )
    # Row 1 has empty lotto; Row 2 has unlisted lotto "99" — both must fall back to Marche (Lot 3)
    civici_csv = (
        "pianoKey,codiceUnivoco,lotto,regione,provincia,comune,procom2021,"
        "denominazione,categoria,indirizzo,stato,statoEsitoWalkin,"
        "dataAttivazione,istatRegione,indirizzoFull,statoOperativo1G\n"
        "piano-italia-1-giga,150410330000001,,Marche,PU,Montecopiolo,41033,,,VIA ROMA 1,"
        "Connesso,Esistente,2026-06-01,11,VIA ROMA 1 MONTECOPIOLO PU,Vendibile\n"
        "piano-italia-1-giga,150410330000002,99,Marche,PU,Montecopiolo,41033,,,VIA ROMA 2,"
        "Connesso,Esistente,2026-06-01,11,VIA ROMA 2 MONTECOPIOLO PU,Vendibile\n"
    )
    montecopiolo_ref = make_municipality(
        codice_istat="099030",
        comune="Montecopiolo",
        provincia="Rimini",
        sigla_provincia="RN",
        regione="Emilia-Romagna",
        codice_regione="08",
        codice_catastale="F478",
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=comuni_csv))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=lotti_csv))
        mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="41033")).mock(
            return_value=httpx.Response(200, text=civici_csv)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))
            stats, procom = await connetti.get_municipality_stats(montecopiolo_ref)
            assert stats.status == "ok"
            assert procom == "41033"
            assert stats.procom_2021 == "041033"
            assert stats.lot_id == "3"
            assert stats.assigned_operator == "FiberCop"
            assert any("historic" in c.lower() for c in stats.caveats)

            r_empty_lot = await connetti.check_address(montecopiolo_ref, "Via Roma", CivicKey("1"))
            r_unlisted_lot = await connetti.check_address(
                montecopiolo_ref, "Via Roma", CivicKey("2")
            )

    assert r_empty_lot.status == "ok"
    assert r_empty_lot.wholesalers == ["FiberCop"]
    assert r_empty_lot.details["lotto"] == "3"

    # R5B-2: unlisted row_lot="99" MUST fall back to Marche (FiberCop), NEVER Emilia-Romagna!
    assert r_unlisted_lot.status == "ok"
    assert r_unlisted_lot.wholesalers == ["FiberCop"]
    assert r_unlisted_lot.details["lotto"] == "99"


async def test_r5b3_connetti_s3_403_vs_waf_403_and_missing_csv_caveat(tmp_path: Path) -> None:
    """R5B-3: distinguish S3 missing-object 403 from generic WAF 403; add caveat on missing CSV."""
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        # Zogno (16246, civici_total > 0): 1st call returns generic WAF 403 -> uncached error!
        # 2nd call returns S3 403 via Server: AmazonS3 header -> cached not_found + caveat!
        zogno_route = mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            side_effect=[
                httpx.Response(
                    403,
                    headers={"Server": "cloudflare"},
                    text="Access denied by rate limiter",
                ),
                httpx.Response(403, headers={"Server": "AmazonS3"}, text=""),
            ]
        )
        # Olbia (90047, civici_total > 0): genuine 404 -> cached not_found + explanatory caveat
        olbia_route = mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="90047")).mock(
            return_value=httpx.Response(404)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path))

            waf_res = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            assert waf_res.status == "error"
            assert zogno_route.call_count == 1

            # Because WAF 403 was NOT negative-cached, next call hits upstream and gets S3 403
            s3_res = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1"))
            assert s3_res.status == "not_found"
            assert zogno_route.call_count == 2
            assert any("per-comune CSV was not available" in c for c in s3_res.caveats)

            # Cached S3 403 hit preserves caveat without extra HTTP request
            s3_cached = await connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("2"))
            assert s3_cached.status == "not_found"
            assert zogno_route.call_count == 2
            assert any("per-comune CSV was not available" in c for c in s3_cached.caveats)

            # Genuine 404 with civici_total > 0 also emits caveat on cold & cached hit
            nf1 = await connetti.check_address(OLBIA_2026_REF, "Corso Umberto", CivicKey("1"))
            nf2 = await connetti.check_address(OLBIA_2026_REF, "Corso Umberto", CivicKey("2"))
            assert nf1.status == "not_found"
            assert nf2.status == "not_found"
            assert olbia_route.call_count == 1
            assert any("per-comune CSV was not available" in c for c in nf1.caveats)
            assert any("per-comune CSV was not available" in c for c in nf2.caveats)


async def test_r5b4_connetti_concurrent_cold_per_comune_coalesces_fetch_and_parse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5B-4: concurrent cold per-comune calls coalesce both HTTP fetch and CSV parsing."""
    import asyncio
    from collections import OrderedDict

    from fibra_italia_mcp.cache import CachedDatasetLoader
    from fibra_italia_mcp.sources import connetti as connetti_mod

    parse_calls = 0
    orig_parse = connetti_mod._parse_comune_civici_csv

    def _counting_parse(data: bytes) -> list[dict[str, str]]:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(data)

    monkeypatch.setattr(connetti_mod, "_parse_comune_civici_csv", _counting_parse)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(CONNETTI_COMUNI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV))
        mock.get(CONNETTI_LOTTI_URL).mock(return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV))
        civici_route = mock.get(CONNETTI_COMUNE_CIVICI_URL.format(procom="16246")).mock(
            return_value=httpx.Response(200, text=SAMPLE_ZOGNO_CIVICI_CSV)
        )
        async with create_stateless_client() as client:
            connetti = ConnettiClient(client, DiskCache(tmp_path / "cold"))
            assert isinstance(connetti._comune_loaders, OrderedDict)
            results = await asyncio.gather(
                *(connetti.check_address(ZOGNO_REF, "Via Ripa", CivicKey("1")) for _ in range(5))
            )
            assert len(connetti._comune_loaders) == 1
            assert isinstance(next(iter(connetti._comune_loaders.values())), CachedDatasetLoader)

    assert all(r.status == "ok" for r in results)
    assert civici_route.call_count == 1
    assert parse_calls == 1

    # Also verify bounded LRU eviction at maxsize=32
    async with create_stateless_client() as client:
        connetti_lru = ConnettiClient(client, DiskCache(tmp_path / "lru"))
        for idx in range(40):
            connetti_lru._get_comune_loader(f"connetti_comune_{idx}.csv")
        assert len(connetti_lru._comune_loaders) == 32
        assert "connetti_comune_0.csv" not in connetti_lru._comune_loaders
        assert "connetti_comune_39.csv" in connetti_lru._comune_loaders


def test_r5d6_r5d9_connetti_oversized_cell_cap_and_pa_text_fallback() -> None:
    """R5D-6 & R5D-9: oversized CSV cells skipped safely; _pa_key_for_municipality text fallback."""
    from fibra_italia_mcp.sources.connetti import _pa_key_for_municipality

    huge_addr = "VIA " + ("ROMA " * 1000) + "1"
    rows = [
        {"indirizzo": huge_addr, "stato": "Connesso", "statooperativo1g": "Vendibile"},
        {"indirizzo": "", "indirizzofull": huge_addr, "stato": "Connesso"},
        {"indirizzo": "VIA RIPA 1", "stato": "Connesso", "statooperativo1g": "Vendibile"},
    ]
    matched = ConnettiClient._find_best_civic_row(rows, ZOGNO_REF, "Via Ripa", CivicKey("1"))
    assert matched is not None
    assert matched["indirizzo"] == "VIA RIPA 1"

    # Oversized-only rows return None cleanly
    assert (
        ConnettiClient._find_best_civic_row(rows[:2], ZOGNO_REF, "Via Roma", CivicKey("1")) is None
    )

    # R5D-9: _pa_key_for_municipality text fallback without sigla_provincia
    assert (
        _pa_key_for_municipality(
            regione="Trentino-Alto Adige",
            istat_regione="04",
            provincia="Bolzano",
        )
        == "pa bolzano"
    )
    assert (
        _pa_key_for_municipality(
            regione="Trentino-Alto Adige",
            istat_regione="4",
            provincia="Bozen",
        )
        == "pa bolzano"
    )
    assert (
        _pa_key_for_municipality(
            regione="Alto Adige",
            istat_regione="",
            provincia="",
        )
        == "pa bolzano"
    )
    assert (
        _pa_key_for_municipality(
            regione="Trentino-Alto Adige",
            istat_regione="04",
            provincia="Trento",
        )
        == "pa trento"
    )
    assert (
        _pa_key_for_municipality(
            regione="Trentino-Alto Adige",
            istat_regione="04",
            provincia="",
        )
        is None
    )
    assert (
        _pa_key_for_municipality(
            regione="Lombardia",
            istat_regione="03",
            provincia="Bolzano",
        )
        is None
    )


async def test_r5b8_r5d9_bul_cleaners_city_id_cache_expiry_and_corrupt_cached_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5B-8 & R5D-9: strict BUL cleaners, city-ID cache expiry/purge, corrupt cached JSON."""
    from fibra_italia_mcp.sources import bul as bul_mod
    from fibra_italia_mcp.sources.bul import _clean_bul_id, _clean_name_str, _clean_str

    # R5B-8: _clean_bul_id rejects placeholders, leading hyphens, negative numbers, non-finite
    for bad_id in (
        "-",
        "--",
        "null",
        "NULL",
        "none",
        "None",
        "na",
        "NA",
        "n/a",
        "N/A",
        "-1",
        "-abc",
        -1,
        -5.0,
        float("nan"),
        float("inf"),
        float("-inf"),
        1.5,
        True,
        False,
        {},
        [],
    ):
        assert _clean_bul_id(bad_id) is None, f"Expected None for {bad_id!r}"
    assert _clean_bul_id(1168) == "1168"
    assert _clean_bul_id(1168.0) == "1168"
    assert _clean_bul_id("abc-123") == "abc-123"
    assert _clean_bul_id(0) == "0"

    # R5B-8: _clean_str & _clean_name_str reject non-finite floats; _clean_name_str filters null/na
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        assert _clean_str(non_finite) is None
        assert _clean_name_str(non_finite) is None
    for name_placeholder in ("null", "NULL", "n/a", "N/A", "na", "NA", "-", "--"):
        assert _clean_name_str(name_placeholder) is None
    assert _clean_name_str("None") == "None"
    assert _clean_name_str("none") == "none"

    # R5D-9: city-ID cache expiry and expired-entry purge when exceeding maxsize
    now_val = [1000.0]
    monkeypatch.setattr(bul_mod.time, "monotonic", lambda: now_val[0])
    cache = DiskCache(tmp_path / "exp")
    async with create_stateless_client() as client:
        bul = BulClient(client, cache)
        bul._set_resolved_city_id("001001", "1001")
        assert bul._get_resolved_city_id("001001") == "1001"
        now_val[0] += bul_mod.BUL_TTL_SECONDS + 1.0
        assert bul._get_resolved_city_id("001001") is None

        # Fill past _RESOLVED_CITY_IDS_MAXSIZE with expired entries, then insert 1 fresh entry
        monkeypatch.setattr(bul_mod, "_RESOLVED_CITY_IDS_MAXSIZE", 3)
        bul._set_resolved_city_id("001001", "1")
        bul._set_resolved_city_id("001002", "2")
        bul._set_resolved_city_id("001003", "3")
        now_val[0] += bul_mod.BUL_TTL_SECONDS + 1.0
        bul._set_resolved_city_id("001004", "4")
        assert list(bul._resolved_city_ids.keys()) == ["001004"]

    # R5D-9: corrupt cached regions JSON, corrupt cached cities JSON, and ValueError from cache.get
    corrupt_cache = DiskCache(tmp_path / "corrupt")
    corrupt_cache.put("bul_regions.json", b"{not-json")
    async with create_stateless_client() as client:
        bul_c = BulClient(client, corrupt_cache)
        assert await bul_c._resolve_city_id_from_cached_regions(OLBIA_2026_REF) is None

        # Valid regions JSON, corrupt region cities JSON -> returns None
        corrupt_cache.put("bul_regions.json", json.dumps([{"id": 20, "name": "Sardegna"}]).encode())
        corrupt_cache.put("bul_region_20_cities.json", b"{corrupt-cities")
        assert await bul_c._resolve_city_id_from_cached_regions(OLBIA_2026_REF) is None

        # ValueError raised by cache.get for region cities key -> caught and returns None
        orig_get = corrupt_cache.get

        def _raising_get(key: str, ttl: float) -> tuple[bytes, bool, float] | None:
            if key == "bul_region_20_cities.json":
                raise ValueError("invalid key")
            return orig_get(key, ttl)

        monkeypatch.setattr(corrupt_cache, "get", _raising_get)
        assert await bul_c._resolve_city_id_from_cached_regions(OLBIA_2026_REF) is None
