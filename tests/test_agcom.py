"""Unit tests for the AGCOM municipal CSV and Visura 20m civic adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
import respx

from fibra_italia_mcp.cache import DiskCache, TTLLRUCache
from fibra_italia_mcp.models import MunicipalityRef
from fibra_italia_mcp.normalization import CivicKey
from fibra_italia_mcp.sources import create_stateless_client
from fibra_italia_mcp.sources.agcom import (
    AGCOM_ARCGIS_ITEM_DATA_URL,
    AGCOM_ARCGIS_SEARCH_URL,
    AGCOM_FIND_CANDIDATES_URL,
    AGCOM_GRID20_QUERY_URL,
    AGCOM_SUGGEST_URL,
    AgcomClient,
)

MILANO_REF = MunicipalityRef(
    codice_istat="015146",
    comune="Milano",
    provincia="Milano",
    sigla_provincia="MI",
    regione="Lombardia",
    codice_regione="03",
    codice_catastale="F205",
)

OLBIA_REF = MunicipalityRef(
    codice_istat="113017",
    comune="Olbia",
    provincia="Gallura Nord-Est Sardegna",
    sigla_provincia="OT",
    regione="Sardegna",
    codice_regione="20",
    codice_catastale="G015",
)

GENOVA_REF = MunicipalityRef(
    codice_istat="010025",
    comune="Genova",
    provincia="Genova",
    sigla_provincia="GE",
    regione="Liguria",
    codice_regione="07",
    codice_catastale="D969",
)

SAMPLE_AGCOM_CSV = (
    "Regione;Provincia;Comune;pro_com;"
    "Celle 20m x 20m raggiunte;Celle 20m x 20m raggiunte_FTTH;Celle 20m x 20m raggiunte_FTTC;"
    "Punti dichiarati;Punti dichiarati_FTTH;"
    "Punti geograficamente distinti;Punti geograficamente distinti_FTTH;"
    "Indirizzi postali distinti;Indirizzi postali distinti_FTTH;"
    "Famiglie Residenti (calcolato);Famiglie raggiunte FTTH (calcolato);"
    "Famiglie raggiunte FTTH 20 m (calcolato);"
    "Copertura FTTH DESI;Confidenza DESI;Copertura FTTH 20m\n"
    "Lombardia;Milano;Milano;15146;"
    "120000;118000;119500;500000;495000;480000;475000;"
    "95000;94000;608569;605335;598800;99,5%;Alta;98,4%\n"
    "Sardegna;Gallura Nord-Est Sardegna;Olbia;113017;"
    "25000;18000;21000;40000;30000;38000;29000;"
    "15000;11000;26000;19500;19000;75,0%;Media;73,1%\n"
)


async def test_agcom_municipal_paginated_discovery_utf8_bom_and_italian_decimals(
    tmp_path: Path,
) -> None:
    page1 = {
        "total": 3,
        "start": 1,
        "num": 2,
        "nextStart": 3,
        "results": [
            {"id": "old_id", "type": "CSV", "title": "Reportistica 260331 Comuni"},
            {"id": "non_csv", "type": "Feature Service", "title": "Reportistica 261231 Comuni"},
        ],
    }
    page2 = {
        "total": 3,
        "start": 3,
        "num": 2,
        "nextStart": -1,
        "results": [
            {"id": "latest_id", "type": "CSV", "title": "Reportistica 260930 Comuni"},
        ],
    }

    with respx.mock(assert_all_called=True) as mock:
        search_route = mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            side_effect=[
                httpx.Response(200, json=page1),
                httpx.Response(200, json=page2),
            ]
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="latest_id")).mock(
            return_value=httpx.Response(200, content=SAMPLE_AGCOM_CSV.encode("utf-8-sig"))
        )

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            stats = await agcom.get_municipality_stats(MILANO_REF)

    assert search_route.call_count == 2
    assert stats.status == "ok"
    assert stats.dataset_title == "Reportistica 260930 Comuni"
    assert stats.data_date == "2026-09-30"
    assert stats.ftth_coverage_desi_pct == pytest.approx(99.5)
    assert stats.ftth_coverage_20m_pct == pytest.approx(98.4)
    assert stats.desi_confidence == "Alta"
    assert stats.resident_households == 608569
    assert stats.ftth_households == 605335
    assert stats.postal_addresses == 95000
    assert stats.ftth_postal_addresses == 94000
    assert stats.grid_20m_cells == 120000
    assert stats.ftth_grid_20m_cells == 118000


async def test_agcom_municipal_cp1252_fallback_and_stale_if_error(tmp_path: Path) -> None:
    cp1252_csv = (
        "Regione;Provincia;Comune;pro_com;Celle 20m x 20m raggiunte;"
        "Celle 20m x 20m raggiunte_FTTH;Indirizzi postali distinti;"
        "Indirizzi postali distinti_FTTH;Famiglie Residenti (calcolato);"
        "Famiglie raggiunte FTTH (calcolato);Copertura FTTH DESI;"
        "Confidenza DESI;Copertura FTTH 20m\n"
        "Lombardia;Milano;Milano;15146;100;90;50;45;1000;950;95,0%;Alta — è;90,0%\n"
    ).encode("cp1252")

    cache = DiskCache(tmp_path)
    csv_path = cache.put("agcom_reportistica_comuni.csv", cp1252_csv)
    cache.put(
        "agcom_reportistica_comuni_meta.json",
        json.dumps({"title": "Reportistica 251231 Comuni", "data_date": "2025-12-31"}).encode(),
    )
    old_mtime = os.path.getmtime(csv_path) - (48 * 3600)
    os.utime(csv_path, (old_mtime, old_mtime))

    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(return_value=httpx.Response(503))
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, cache)
            stats = await agcom.get_municipality_stats(MILANO_REF)

    assert stats.status == "ok"
    assert stats.ftth_coverage_desi_pct == pytest.approx(95.0)
    assert stats.data_date == "2025-12-31"
    assert any("stale" in c.lower() for c in stats.caveats)


async def test_agcom_visura_3_stage_suggest_and_grid_query(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        suggest_route = mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI)", "magicKey": "MK_COMUNE", "isCollection": True},
                            {"text": "Milano Marittima (RA)", "magicKey": "MK_WRONG"},
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI), VIA TORINO", "magicKey": "MK_VIA"},
                            {"text": "Milano (MI), VIA TORINOTTO", "magicKey": "MK_OTHER"},
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI), VIA TORINO, 20", "magicKey": "MK_20"},
                            {"text": "Milano (MI), VIA TORINO, 2", "magicKey": "MK_2"},
                        ]
                    },
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Milano (MI), VIA TORINO, 2",
                            "location": {"x": 9.1885, "y": 45.4637},
                            "attributes": {
                                "City": "Milano",
                                "Subregion": "MI",
                                "Identificativo cella 20 metri": "20MN2483800E4257380",
                            },
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "20MN2483800E4257380",
                                "wired_data": "05/10/2026",
                                "speed_down_exp": 1000,
                                "speed_down_exp_text": "300 - 10 Giga",
                                "infrastruttura_ftthb_all": "FiberCop; Open Fiber",
                                "infrastruttura_vdsl_all": "-",
                                "ftth_best": "300 - 10 Giga [FTTH]",
                                "fttc_best": "-",
                                "tipologia": "Passivo/Attivo",
                                "n_infrastrutture_totali_fwa": "2",
                                "n_infrastrutture_totali_4g": "4",
                                "n_infrastrutture_totali_5g": "3",
                                "lon": 9.1885,
                                "lat": 45.4637,
                            }
                        }
                    ]
                },
            )
        )

        civic_cache: TTLLRUCache = TTLLRUCache(maxsize=16, ttl_seconds=60.0)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path), civic_cache=civic_cache)
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
            # Second identical call hits civic_cache (no extra HTTP requests)
            res2 = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert suggest_route.call_count == 3
    assert res == res2
    assert res.status == "ok"
    assert res.source == "agcom_visura_20m"
    assert res.source_kind == "institutional_grid_20m"
    assert res.ftth_status == "available"
    assert res.best_technology == "FTTH"
    assert res.wholesalers == ["FiberCop", "Open Fiber"]
    assert res.max_download_mbps == 1000.0
    assert res.max_upload_mbps is None
    assert res.grid_20m_id == "20MN2483800E4257380"
    assert res.data_date == "05/10/2026"
    assert res.coordinates is not None
    assert res.coordinates.lat == pytest.approx(45.4637)
    assert res.details["secondary_non_ftth_tech"] == "FWA"
    assert res.details["fwa_count"] == 2
    assert res.details["mobile_4g_count"] == 4
    assert res.details["mobile_5g_count"] == 3
    assert res.details["speed_down_exp_text"] == "300 - 10 Giga"


async def test_agcom_visura_sardegna_sigla_fallback(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                # AGCOM still lists Olbia under historic (SS) while ISTAT 2026 has (OT)
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Olbia (SS)", "magicKey": "MK_OLBIA"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Olbia (SS), CORSO UMBERTO I", "magicKey": "MK_CORSO"}
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Olbia (SS), CORSO UMBERTO I, 10", "magicKey": "MK_10"}
                        ]
                    },
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Olbia (SS), CORSO UMBERTO I, 10",
                            "location": {"x": 9.496, "y": 40.923},
                            "attributes": {"City": "Olbia", "Subregion": "SS"},
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "20MN100E200",
                                "wired_data": "05/10/2026",
                                "speed_down_exp": 150,
                                "speed_down_exp_text": "100 - 150",
                                "infrastruttura_ftthb_all": "-",
                                "ftth_best": "-",
                                "fttc_best": "100 - 150 [FTTC-200]",
                                "n_infrastrutture_totali_fwa": "1",
                            }
                        }
                    ]
                },
            )
        )

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(OLBIA_REF, "Corso Umberto I", CivicKey("10"))

    assert res.status == "ok"
    assert res.ftth_status == "unavailable"
    assert res.best_technology == "FTTC"
    assert res.wholesalers == []
    assert res.details["secondary_non_ftth_tech"] == "FTTC"
    assert res.details["fttc_best"] == "100 - 150 [FTTC-200]"


async def test_agcom_visura_rejects_cross_city_mismatch(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI)", "magicKey": "MK_MI"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "MK_V"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI), VIA TORINO, 2", "magicKey": "MK_2"}
                        ]
                    },
                ),
            ]
        )
        # Geocode erroneously returns Torino instead of Milano -> MUST REJECT!
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Torino (TO), VIA MILANO, 2",
                            "location": {"x": 7.6869, "y": 45.0703},
                            "attributes": {"City": "Torino", "Subregion": "TO"},
                        }
                    ]
                },
            )
        )

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert res.status == "not_found"
    assert res.ftth_status == "unknown"
    assert any("mismatch" in c.lower() for c in res.caveats)


async def test_agcom_visura_enforces_exact_3_tuple_civic_color_equality(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Genova (GE)", "magicKey": "MK_GE"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Genova (GE), VIA XX SETTEMBRE", "magicKey": "MK_XX"}
                        ]
                    },
                ),
                # Only plain "10" exists; query asks for "10 rosso" -> MUST NOT MATCH!
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Genova (GE), VIA XX SETTEMBRE, 10", "magicKey": "MK_10"}
                        ]
                    },
                ),
            ]
        )

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(
                GENOVA_REF,
                "Via XX Settembre",
                CivicKey("10", "", "R"),
            )

    assert res.status == "not_found"
    assert res.ftth_status == "unknown"


async def test_agcom_visura_matches_red_civic_and_fwa_only_point_geometry(
    tmp_path: Path,
) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Genova (GE)", "magicKey": "MK_GE"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Genova (GE), VIA XX SETTEMBRE", "magicKey": "MK_XX"}
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Genova (GE), VIA XX SETTEMBRE, 10", "magicKey": "MK_10"},
                            {"text": "Genova (GE), VIA XX SETTEMBRE, 10/R", "magicKey": "MK_10R"},
                        ]
                    },
                ),
            ]
        )
        # No grid_20m_id in candidate attributes -> falls back to WGS84 point geometry query
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Genova (GE), VIA XX SETTEMBRE, 10/R",
                            "location": {"x": 8.936, "y": 44.407},
                            "attributes": {"City": "Genova", "Subregion": "GE"},
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "20MN999E888",
                                "wired_data": "05/10/2026",
                                "speed_down_exp": 100,
                                "speed_down_exp_text": "30 - 100",
                                "infrastruttura_ftthb_all": "-",
                                "ftth_best": "-",
                                "fttc_best": "-",
                                "n_infrastrutture_totali_fwa": "2",
                            }
                        }
                    ]
                },
            )
        )

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(
                GENOVA_REF,
                "Via XX Settembre",
                CivicKey("10", "", "R"),
            )

    assert res.status == "ok"
    assert res.ftth_status == "unavailable"
    assert res.best_technology == "FWA"
    assert res.wholesalers == []
    assert res.coordinates is not None
    assert res.coordinates.lat == pytest.approx(44.407)
    assert res.details["secondary_non_ftth_tech"] == "FWA"


async def test_agcom_visura_isolates_errors_and_never_caches_them(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(500),
                httpx.ConnectTimeout("timed out"),
            ]
        )
        civic_cache: TTLLRUCache = TTLLRUCache(maxsize=16, ttl_seconds=60.0)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path), civic_cache=civic_cache)
            res1 = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
            res2 = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert route.call_count == 2  # second call was NOT served from cache
    assert res1.status == "error"
    assert res1.error is not None
    assert res2.status == "error"
    assert len(civic_cache) == 0


async def test_agcom_visura_trailing_comma_suggestions_avoid_double_comma(
    tmp_path: Path,
) -> None:
    """Regression: live AGCOM suggest returns trailing commas ('Milano, ', ...)."""
    sent_texts: list[str] = []

    def _suggest_handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        params = parse_qs(request.content.decode("utf-8"))
        text = params.get("text", [""])[0]
        sent_texts.append(text)
        assert ",," not in text, f"Double comma sent to AGCOM suggest: {text!r}"
        if text == "Milano":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Milano, ", "magicKey": "MK_MI"}]},
            )
        if text == "Milano, Via Torino":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Milano, VIA TORINO, ", "magicKey": "MK_STR"}]},
            )
        if text == "Milano, VIA TORINO, 2":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Milano, VIA TORINO, 2", "magicKey": "MK_CIV2"}]},
            )
        raise AssertionError(f"Unexpected suggest text: {text!r}")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(side_effect=_suggest_handler)
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Milano, VIA TORINO, 2",
                            "location": {"x": 9.1878, "y": 45.4635},
                            "attributes": {
                                "City": "Milano",
                                "Identificativo cella 20 metri": "20MN2483800E4257380",
                            },
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "20MN2483800E4257380",
                                "wired_data": "05/10/2026",
                                "speed_down_exp": 1000,
                                "speed_down_exp_text": "300 - 10 Giga",
                                "infrastruttura_ftthb_all": "FiberCop; Open Fiber",
                                "ftth_best": "300 - 10 Giga",
                                "fttc_best": "-",
                                "n_infrastrutture_totali_fwa": "0",
                            }
                        }
                    ]
                },
            )
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert res.status == "ok"
    assert res.wholesalers == ["FiberCop", "Open Fiber"]
    assert sent_texts == ["Milano", "Milano, Via Torino", "Milano, VIA TORINO, 2"]


async def test_agcom_municipal_corrupt_csv_does_not_poison_cache_or_meta(
    tmp_path: Path,
) -> None:
    """CR-2: corrupt/HTML/missing-header CSV leaves valid stale cache & meta intact."""
    cache = DiskCache(tmp_path)
    valid_bytes = SAMPLE_AGCOM_CSV.encode("utf-8")
    valid_meta = json.dumps(
        {"item_id": "good_id", "title": "Reportistica 260331 Comuni", "data_date": "2026-03-31"}
    ).encode("utf-8")
    csv_path = cache.put("agcom_reportistica_comuni.csv", valid_bytes)
    meta_path = cache.put("agcom_reportistica_comuni_meta.json", valid_meta)
    old_mtime = os.path.getmtime(csv_path) - (48 * 3600)
    os.utime(csv_path, (old_mtime, old_mtime))

    search_payload = {
        "total": 1,
        "start": 1,
        "num": 100,
        "nextStart": -1,
        "results": [{"id": "bad_id", "type": "CSV", "title": "Reportistica 260930 Comuni"}],
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=search_payload)
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="bad_id")).mock(
            return_value=httpx.Response(200, text="<html>Service Unavailable</html>")
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, cache)
            stats = await agcom.get_municipality_stats(MILANO_REF)

    assert stats.status == "ok"
    assert stats.ftth_coverage_desi_pct == pytest.approx(99.5)
    assert stats.data_date == "2026-03-31"
    assert any("stale" in c.lower() for c in stats.caveats)
    assert csv_path.read_bytes() == valid_bytes
    assert meta_path.read_bytes() == valid_meta


async def test_agcom_visura_arcgis_http200_error_on_suggest_returns_error_and_not_cached(
    tmp_path: Path,
) -> None:
    """CR-3: HTTP 200 ArcGIS error payload on suggest must return error and not cache."""
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(AGCOM_SUGGEST_URL).mock(
            return_value=httpx.Response(
                200,
                json={"error": {"code": 500, "message": "Overloaded"}},
            )
        )
        civic_cache: TTLLRUCache = TTLLRUCache(maxsize=16, ttl_seconds=60.0)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path), civic_cache=civic_cache)
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert route.call_count == 1
    assert res.status == "error"
    assert res.error is not None
    assert "Overloaded" in res.error
    assert len(civic_cache) == 0


async def test_agcom_visura_arcgis_http200_error_on_grid20_returns_error_and_not_cached(
    tmp_path: Path,
) -> None:
    """CR-3: HTTP 200 ArcGIS error payload on Grid20 query must return error and not cache."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI)", "magicKey": "MK_MI"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "MK_V"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI), VIA TORINO, 2", "magicKey": "MK_2"}
                        ]
                    },
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Milano (MI), VIA TORINO, 2",
                            "location": {"x": 9.1885, "y": 45.4637},
                            "attributes": {
                                "City": "Milano",
                                "Subregion": "MI",
                                "Identificativo cella 20 metri": "20MN2483800E4257380",
                            },
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                json={"error": {"code": 500, "message": "Overloaded"}},
            )
        )
        civic_cache: TTLLRUCache = TTLLRUCache(maxsize=16, ttl_seconds=60.0)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path), civic_cache=civic_cache)
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert res.status == "error"
    assert res.error is not None
    assert "Overloaded" in res.error
    assert len(civic_cache) == 0


@pytest.mark.parametrize(
    ("requested_street", "wrong_suggestion"),
    [
        ("Strada Statale 16", "Milano (MI), STRADA STATALE 18"),
        ("Via San Marco", "Milano (MI), VIA SAN PAOLO"),
        ("Via del Corso", "Milano (MI), VIA DEL CAMPO"),
    ],
)
async def test_agcom_visura_rejects_street_token_false_positives(
    tmp_path: Path,
    requested_street: str,
    wrong_suggestion: str,
) -> None:
    """CR-4: AGCOM Stage 2 street matching rejects numeric and stop-particle collisions."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI)", "magicKey": "MK_MI"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": wrong_suggestion, "magicKey": "MK_WRONG"}]},
                ),
            ]
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, requested_street, CivicKey("10"))

    assert res.status == "not_found"
    assert res.ftth_status == "unknown"
