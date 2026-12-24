"""Unit tests for the Connetti Italia PNRR and Infratel BUL institutional adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
import respx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import MunicipalityRef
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

ZOGNO_REF = MunicipalityRef(
    codice_istat="016246",
    comune="Zogno",
    provincia="Bergamo",
    sigla_provincia="BG",
    regione="Lombardia",
    codice_regione="03",
    codice_catastale="M184",
)

OLBIA_2026_REF = MunicipalityRef(
    codice_istat="113017",
    comune="Olbia",
    provincia="Gallura Nord-Est Sardegna",
    sigla_provincia="OT",
    regione="Sardegna",
    codice_regione="20",
    codice_catastale="G015",
)

SETTEVILLE_MERGED_REF = MunicipalityRef(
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
        mock.get(CONNETTI_COMUNI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV)
        )
        mock.get(CONNETTI_LOTTI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV)
        )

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
        mock.get(CONNETTI_COMUNI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV)
        )
        mock.get(CONNETTI_LOTTI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV)
        )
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
        mock.get(CONNETTI_COMUNI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_COMUNI_CSV)
        )
        mock.get(CONNETTI_LOTTI_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_LOTTI_CSV)
        )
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

    old_mtime = os.path.getmtime(comuni_path) - (48 * 3600)
    for p in (comuni_path, lotti_path, civici_path):
        os.utime(p, (old_mtime, old_mtime))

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
    old_mtime = os.path.getmtime(city_path) - (48 * 3600)
    os.utime(city_path, (old_mtime, old_mtime))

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
