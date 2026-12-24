"""Unit tests for the AGCOM municipal CSV and Visura 20m civic adapter."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from fibra_italia_mcp.cache import DiskCache, TTLLRUCache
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
from tests.conftest import (
    BOLZANO_REF,
    FIRENZE_REF,
    MILANO_REF,
    OLBIA_REF,
    ROMA_REF,
    ZOGNO_REF,
    age_file,
    make_municipality,
)

GENOVA_REF = make_municipality(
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
    age_file(csv_path, 48 * 3600)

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
    assert res.data_date == "2026-10-05"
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
                        "suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "MK_2"}]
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
                # Only plain "10" exists; "10 rosso" + base_number retry -> MUST NOT MATCH!
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Genova (GE), VIA XX SETTEMBRE, 10", "magicKey": "MK_10"}
                        ]
                    },
                ),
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
        grid_params_seen: list[dict[str, str]] = []

        def _grid_point_handler(request: httpx.Request) -> httpx.Response:
            grid_params_seen.append(dict(request.url.params.items()))
            return httpx.Response(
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

        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_point_handler)

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(
                GENOVA_REF,
                "Via XX Settembre",
                CivicKey("10", "", "R"),
            )

    assert len(grid_params_seen) == 1
    assert "where" not in grid_params_seen[0]
    assert grid_params_seen[0]["geometryType"] == "esriGeometryPoint"
    assert grid_params_seen[0]["inSR"] == "4326"
    assert grid_params_seen[0]["spatialRel"] == "esriSpatialRelIntersects"
    assert json.loads(grid_params_seen[0]["geometry"]) == {"x": 8.936, "y": 44.407}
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
    age_file(csv_path, 48 * 3600)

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
                        "suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "MK_2"}]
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

    def _suggest_handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        text = parse_qs(request.content.decode("utf-8")).get("text", [""])[0]
        if text == "Milano":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Milano (MI)", "magicKey": "MK_MI"}]},
            )
        return httpx.Response(
            200,
            json={"suggestions": [{"text": wrong_suggestion, "magicKey": "MK_WRONG"}]},
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(side_effect=_suggest_handler)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, requested_street, CivicKey("10"))

    assert res.status == "not_found"
    assert res.ftth_status == "unknown"


async def test_agcom_municipal_live_postal_address_headers(tmp_path: Path) -> None:
    """R2D-3: live AGCOM CSV headers with '(se fornito/disponibile)' populate postal counts."""
    live_csv = (
        "Regione;Provincia;Comune;pro_com;"
        "Celle 20m x 20m raggiunte;Celle 20m x 20m raggiunte_FTTH;"
        "Indirizzi postali distinti (se fornito/disponibile);"
        "Indirizzi postali distinti (se forniti/disponibili)_FTTH;"
        "Famiglie Residenti (calcolato);Famiglie raggiunte FTTH (calcolato);"
        "Copertura FTTH DESI;Confidenza DESI;Copertura FTTH 20m\n"
        "Lombardia;Milano;Milano;15146;120000;118000;95000;94000;608569;605335;99,5%;Alta;98,4%\n"
    )
    search_payload = {
        "total": 1,
        "start": 1,
        "num": 100,
        "nextStart": -1,
        "results": [{"id": "live_id", "type": "CSV", "title": "Reportistica 260930 Comuni"}],
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=search_payload)
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="live_id")).mock(
            return_value=httpx.Response(200, content=live_csv.encode("utf-8-sig"))
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            stats = await agcom.get_municipality_stats(MILANO_REF)

    assert stats.status == "ok"
    assert stats.postal_addresses == 95000
    assert stats.ftth_postal_addresses == 94000


async def test_agcom_municipal_no_double_parse_warm_skip_and_atomic_stale_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2B-12: cold fetch parses once, warm skips DiskCache.get, stale preserves true data_date."""
    from fibra_italia_mcp.sources import agcom as agcom_mod

    parse_calls = 0
    orig_parse = agcom_mod._parse_agcom_municipal_csv

    def _counting_parse(data: bytes) -> dict[str, dict[str, object]]:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(data)

    monkeypatch.setattr(agcom_mod, "_parse_agcom_municipal_csv", _counting_parse)

    cache = DiskCache(tmp_path)
    disk_get_calls = 0
    orig_get = cache.get

    def _counting_get(key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        nonlocal disk_get_calls
        disk_get_calls += 1
        return orig_get(key, ttl_seconds)

    monkeypatch.setattr(cache, "get", _counting_get)

    search_old = {
        "total": 1,
        "start": 1,
        "num": 100,
        "nextStart": -1,
        "results": [{"id": "id_old", "type": "CSV", "title": "Reportistica 260331 Comuni"}],
    }
    search_new = {
        "total": 1,
        "start": 1,
        "num": 100,
        "nextStart": -1,
        "results": [{"id": "id_new", "type": "CSV", "title": "Reportistica 260930 Comuni"}],
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            side_effect=[
                httpx.Response(200, json=search_old),
                httpx.Response(200, json=search_new),
            ]
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="id_old")).mock(
            return_value=httpx.Response(200, content=SAMPLE_AGCOM_CSV.encode("utf-8"))
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="id_new")).mock(
            return_value=httpx.Response(503)
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, cache)
            s1 = await agcom.get_municipality_stats(MILANO_REF)
            assert s1.status == "ok"
            assert s1.data_date == "2026-03-31"
            assert parse_calls == 1

            reads_after_cold = disk_get_calls
            s2 = await agcom.get_municipality_stats(OLBIA_REF)
            assert s2.status == "ok"
            assert s2.data_date == "2026-03-31"
            assert disk_get_calls == reads_after_cold
            assert parse_calls == 1

            # Age cached CSV beyond TTL so refresh runs, discovers 2026-09-30, then 503s
            csv_path = cache._resolve_key_path("agcom_reportistica_comuni.csv")
            age_file(csv_path, 48 * 3600)

            s3 = await agcom.get_municipality_stats(MILANO_REF)
            assert s3.status == "ok"
            assert s3.data_date == "2026-03-31"
            assert any("stale" in c.lower() for c in s3.caveats)


async def test_agcom_stage3_and_stage4_reject_street_prefix_collision(tmp_path: Path) -> None:
    """R2B-1: VIA TORINOTTO, 2 must never be accepted for VIA TORINO, 2 in Stage 3 or Stage 4."""
    # Case 1: Stage 3 returns VIA TORINOTTO, 2 -> rejected
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "S"}]},
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            {"text": "Milano (MI), VIA TORINOTTO, 2", "magicKey": "BAD"}
                        ]
                    },
                ),
            ]
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "s3"))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
    assert res.status == "not_found"

    # Case 2: Stage 4 candidate returns VIA TORINOTTO, 2 -> rejected
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "S"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "C"}]},
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Milano (MI), VIA TORINOTTO, 2",
                            "location": {"x": 9.1885, "y": 45.4637},
                            "attributes": {"City": "Milano", "Subregion": "MI"},
                        }
                    ]
                },
            )
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "s4"))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
    assert res.status == "not_found"


async def test_agcom_bilingual_bolzano_stage3_preslash_retry_and_nested_grid_id(
    tmp_path: Path,
) -> None:
    """R2D-2 & R2D-6: Bolzano/Bozen retries pre-slash Stage 3, accepts bilingual City & AgcomIds."""
    bolzano_ref = BOLZANO_REF.model_copy(update={"comune": "Bolzano"})
    sent_texts: list[str] = []

    def _suggest_handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        text = parse_qs(request.content.decode("utf-8")).get("text", [""])[0]
        sent_texts.append(text)
        if text == "Bolzano":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Bolzano/Bozen, ", "magicKey": "MK_BZ"}]},
            )
        if text == "Bolzano/Bozen, Via Museo":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Bolzano/Bozen, VIA MUSEO, ", "magicKey": "MK_ST"}]},
            )
        if text == "Bolzano/Bozen, VIA MUSEO, 43":
            return httpx.Response(200, json={"suggestions": []})
        if text == "Bolzano, VIA MUSEO, 43":
            return httpx.Response(
                200,
                json={
                    "suggestions": [{"text": "Bolzano/Bozen, VIA MUSEO, 43", "magicKey": "MK_43"}]
                },
            )
        raise AssertionError(f"Unexpected suggest text: {text!r}")

    grid_where_seen: list[str] = []

    def _grid_handler(request: httpx.Request) -> httpx.Response:
        grid_where_seen.append(str(request.url.params.get("where", "")))
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "attributes": {
                            "key_str_grid_20": "20MN_BZ_GRID_43",
                            "wired_data": "05/10/2026",
                            "speed_down_exp": "1.000",
                            "speed_down_exp_text": "300 - 10 Giga",
                            "infrastruttura_ftthb_all": "FiberCop",
                            "ftth_best": "300 - 10 Giga [FTTH]",
                            "fttc_best": "-",
                            "n_infrastrutture_totali_fwa": "0",
                            "lat": 0.0,
                            "lon": 0.0,
                        }
                    }
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(side_effect=_suggest_handler)
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "Bolzano/Bozen, VIA MUSEO, 43",
                            "location": {"x": 11.350, "y": 46.500},
                            "attributes": {
                                "City": "Bolzano/Bozen",
                                "Subregion": "BZ",
                                "AgcomIds": {"gridid_20m": "20MN_BZ_GRID_43"},
                            },
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(bolzano_ref, "Via Museo", CivicKey("43"))

    assert res.status == "ok"
    assert res.ftth_status == "available"
    assert res.grid_20m_id == "20MN_BZ_GRID_43"
    assert grid_where_seen == ["key_str_grid_20='20MN_BZ_GRID_43'"]
    # Null-island (0.0, 0.0) in grid attrs must fall back to candidate location (46.5, 11.35)
    assert res.coordinates is not None
    assert res.coordinates.lat == pytest.approx(46.5)
    assert res.coordinates.lon == pytest.approx(11.35)
    assert res.data_date == "2026-10-05"
    assert res.max_download_mbps == 1000.0
    assert "Bolzano, VIA MUSEO, 43" in sent_texts


async def test_agcom_stage2_variants_and_stage3_base_number_retry(tmp_path: Path) -> None:
    """R2D-5 & R2B-9: Stage 2 retries street variants; Stage 3 retries base_number on miss."""
    sent_texts: list[str] = []

    def _suggest_handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        text = parse_qs(request.content.decode("utf-8")).get("text", [""])[0]
        sent_texts.append(text)
        if text == "Genova":
            return httpx.Response(
                200,
                json={"suggestions": [{"text": "Genova (GE)", "magicKey": "MK_GE"}]},
            )
        if text == "Genova (GE), Via 20 Settembre":
            return httpx.Response(200, json={"suggestions": []})
        if text == "Genova (GE), via xx settembre":
            return httpx.Response(
                200,
                json={
                    "suggestions": [{"text": "Genova (GE), VIA XX SETTEMBRE", "magicKey": "MK_XX"}]
                },
            )
        if text == "Genova (GE), VIA XX SETTEMBRE, 10 R":
            # Non-empty list that lacks 10/R -> must retry with base_number "10"!
            return httpx.Response(
                200,
                json={
                    "suggestions": [
                        {"text": "Genova (GE), VIA XX SETTEMBRE, 10", "magicKey": "MK_10"}
                    ]
                },
            )
        if text == "Genova (GE), VIA XX SETTEMBRE, 10":
            return httpx.Response(
                200,
                json={
                    "suggestions": [
                        {"text": "Genova (GE), VIA XX SETTEMBRE, 10", "magicKey": "MK_10"},
                        {"text": "Genova (GE), VIA XX SETTEMBRE, 10/R", "magicKey": "MK_10R"},
                    ]
                },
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
                            "address": "Genova (GE), VIA XX SETTEMBRE, 10/R",
                            "location": {"x": 8.936, "y": 44.407},
                            "attributes": {
                                "City": "Genova",
                                "Subregion": "GE",
                                # Unsafe grid ID must be ignored in favor of point geometry
                                "AgcomIds": {"gridid_20m": "bad' OR '1'='1"},
                            },
                        }
                    ]
                },
            )
        )
        grid_params_seen: list[dict[str, str]] = []

        def _unsafe_grid_handler(request: httpx.Request) -> httpx.Response:
            grid_params_seen.append(dict(request.url.params.items()))
            return httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "20MN999E888",
                                "wired_data": "05/10/2026",
                                "speed_down_exp": -1,
                                "infrastruttura_ftthb_all": "Open Fiber",
                                "ftth_best": "1000",
                            }
                        }
                    ]
                },
            )

        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_unsafe_grid_handler)
        civic_cache: TTLLRUCache = TTLLRUCache(maxsize=16, ttl_seconds=60.0)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path), civic_cache=civic_cache)
            res = await agcom.check_address(GENOVA_REF, "Via 20 Settembre", CivicKey("10", "", "R"))

    assert len(grid_params_seen) == 1
    assert "where" not in grid_params_seen[0]
    assert grid_params_seen[0]["geometryType"] == "esriGeometryPoint"
    assert grid_params_seen[0]["inSR"] == "4326"
    assert grid_params_seen[0]["spatialRel"] == "esriSpatialRelIntersects"
    assert res.status == "ok"
    assert res.ftth_status == "available"
    # Negative speed sentinel must be rejected -> None
    assert res.max_download_mbps is None
    assert ("agcom", "010025", "via 20 settembre", CivicKey("10", "", "R")) in civic_cache


def test_agcom_sigla_parsing_sardegna_guard_and_numeric_helpers() -> None:
    """R2B-6, R2B-13, R2B-14: sigla extraction, Sardegna prov guard, number parsers."""
    from fibra_italia_mcp.normalization import parse_italian_int
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_municipality,
        _extract_sigla_from_text,
        _parse_optional_float,
        _select_stage1_municipality,
    )

    # R2B-6: reject non-sigla comma tokens and pick LAST parenthesized sigla
    assert _extract_sigla_from_text("Milano, VIA ROMA, SN") is None
    assert _extract_sigla_from_text("Milano, VIA ROMA, SC") is None
    assert _extract_sigla_from_text("Milano, VIA PIO, II") is None
    assert _extract_sigla_from_text("Milano, VIA TEST, AB") is None
    assert _extract_sigla_from_text("Borgo (AB), Milano (MI)") == "MI"
    assert _extract_sigla_from_text("Milano (MI), VIA ROMA (SN)") == "MI"
    assert _extract_sigla_from_text("Milano, VIA ROMA (SN)") is None
    assert _extract_sigla_from_text("Milano, MI, VIA ROMA, SN") == "MI"

    # R2B-14: conflicting sug_sigla rejected even for provincial capital (comune == provincia)
    assert (
        _select_stage1_municipality(
            [{"text": "Milano (TO)", "magicKey": "BAD"}],
            MILANO_REF,
        )
        is None
    )

    # R2B-6: Sardegna full-province fallback rejects non-Sardegna province names
    assert not _candidate_matches_municipality(
        {"address": "Olbia, VIA ROMA, 1", "attributes": {"City": "Olbia", "Subregion": "Milano"}},
        OLBIA_REF,
    )
    assert _candidate_matches_municipality(
        {"address": "Olbia, VIA ROMA, 1", "attributes": {"City": "Olbia", "Subregion": "Sassari"}},
        OLBIA_REF,
    )

    # R2B-6: municipality segment matching (not substring `in`)
    assert not _candidate_matches_municipality(
        {"address": "Romano di Lombardia, VIA GARIBALDI, 1", "attributes": {}},
        ROMA_REF,
    )
    assert not _candidate_matches_municipality(
        {"address": "Milano, VIA ROMA, 1", "attributes": {}},
        ROMA_REF,
    )

    # R2B-13: number parsing edge cases
    assert parse_italian_int("0.123") == 0
    assert parse_italian_int("1.234") == 1234
    assert parse_italian_int("NaN") is None
    assert parse_italian_int("inf") is None
    assert _parse_optional_float("NaN") is None
    assert _parse_optional_float("inf") is None
    assert _parse_optional_float("9.188") == pytest.approx(9.188)
    assert _parse_optional_float("1.000", allow_thousands_dot=True) == pytest.approx(1000.0)


def test_agcom_stage4_html_br_suffix_and_trailing_cap_validation() -> None:
    """Real geo3.agcom.it Stage 4 addresses append ', CAP, SIGLA<br><br>Affidabilit...'."""
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_municipality,
        _candidate_matches_street_and_civic,
    )

    bolzano_ref = BOLZANO_REF.model_copy(update={"comune": "Bolzano"})
    firenze_ref = FIRENZE_REF

    milano_cand = {
        "address": (
            "Milano, VIA TORINO, 2, 20123, MI<br><br>Affidabilit&agrave localizzazione<br>"
            "Massima<br><br>Identificativo cella 20 metri<br>20MN2483800E4257380<br>"
        ),
        "attributes": {"City": "Milano", "StAddr": "VIA TORINO"},
    }
    assert _candidate_matches_municipality(milano_cand, MILANO_REF)
    assert _candidate_matches_street_and_civic(
        milano_cand, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
    )

    # Wrong sigla before <br> must still be rejected
    wrong_sigla_cand = {
        "address": "Milano, VIA TORINO, 2, 10123, TO<br><br>Affidabilit&agrave<br>",
        "attributes": {"City": "Milano", "StAddr": "VIA TORINO"},
    }
    assert not _candidate_matches_municipality(wrong_sigla_cand, MILANO_REF)

    # Wrong street or civic before CAP/<br> must still be rejected
    wrong_street_cand = {
        "address": "Milano, VIA TORINOTTO, 2, 20123, MI<br><br>Massima<br>",
        "attributes": {"City": "Milano", "StAddr": "VIA TORINOTTO"},
    }
    assert not _candidate_matches_street_and_civic(
        wrong_street_cand, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
    )
    assert not _candidate_matches_street_and_civic(
        milano_cand, "Via Torino", "VIA TORINO", CivicKey("20"), MILANO_REF
    )

    # Bilingual Bolzano/Bozen and Firenze red civic with CAP + <br>
    bz_cand = {
        "address": "Bolzano/Bozen, VIA MUSEO, 43, 39100, BZ<br><br>Massima<br>",
        "attributes": {"City": "Bolzano/Bozen", "StAddr": "VIA MUSEO"},
    }
    assert _candidate_matches_municipality(bz_cand, bolzano_ref)
    assert _candidate_matches_street_and_civic(
        bz_cand, "Via Museo", "VIA MUSEO", CivicKey("43"), bolzano_ref
    )

    fi_red_cand = {
        "address": "Firenze, VIA CALZAIUOLI, 10 R, 50122, FI<br><br>Massima<br>",
        "attributes": {"City": "Firenze", "StAddr": "VIA CALZAIUOLI"},
    }
    assert _candidate_matches_municipality(fi_red_cand, firenze_ref)
    assert _candidate_matches_street_and_civic(
        fi_red_cand, "Via dei Calzaiuoli", "VIA CALZAIUOLI", CivicKey("10", "", "R"), firenze_ref
    )
    assert not _candidate_matches_street_and_civic(
        fi_red_cand, "Via dei Calzaiuoli", "VIA CALZAIUOLI", CivicKey("10"), firenze_ref
    )


async def test_r3b1_stage5_grid_id_empty_features_retries_once_with_point_query(
    tmp_path: Path,
) -> None:
    """R3B-1 & R3C-1: empty grid_id attribute query retries ONCE with spatial point geometry."""
    grid_calls: list[dict[str, str]] = []

    def _grid_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params.items())
        grid_calls.append(params)
        if "where" in params:
            return httpx.Response(200, json={"features": []})
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "attributes": {
                            "key_str_grid_20": "20MN_SPATIAL_HIT",
                            "wired_data": "05/10/2026",
                            "speed_down_exp": 1000,
                            "speed_down_exp_text": "300 - 10 Giga",
                            "infrastruttura_ftthb_all": "FiberCop",
                            "ftth_best": "300 - 10 Giga [FTTH]",
                            "fttc_best": "-",
                            "n_infrastrutture_totali_fwa": "0",
                        }
                    }
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "S"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "C"}]},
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
                                "Identificativo cella 20 metri": "20MN_STALE_ID",
                            },
                        }
                    ]
                },
            )
        )
        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert len(grid_calls) == 2
    assert grid_calls[0]["where"] == "key_str_grid_20='20MN_STALE_ID'"
    assert "where" not in grid_calls[1]
    assert grid_calls[1]["geometryType"] == "esriGeometryPoint"
    assert grid_calls[1]["inSR"] == "4326"
    assert grid_calls[1]["spatialRel"] == "esriSpatialRelIntersects"
    assert json.loads(grid_calls[1]["geometry"]) == {"x": 9.1885, "y": 45.4637}
    assert res.status == "ok"
    assert res.ftth_status == "available"
    assert res.grid_20m_id == "20MN_SPATIAL_HIT"


def test_r3b2_r3b3_r3b4_r3b5_agcom_address_parsing_and_stage3_fixes() -> None:
    """R3B-2, R3B-3, R3B-4, R3B-5: empty City, province segments, Stage 3 CAP, 2-part CAP."""
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_municipality,
        _extract_street_and_civic_from_text,
        _is_municipality_segment,
        _select_stage3_civic,
    )

    # R3B-2: empty string "" or "-" City attr must NOT bypass municipality segment fallback
    assert not _candidate_matches_municipality(
        {"address": "Torino, VIA ROMA, 1", "attributes": {"City": ""}},
        MILANO_REF,
    )
    assert not _candidate_matches_municipality(
        {"address": "Torino, VIA ROMA, 1", "attributes": {"City": "-"}},
        MILANO_REF,
    )
    assert _candidate_matches_municipality(
        {"address": "Milano, VIA TORINO, 2", "attributes": {"City": ""}},
        MILANO_REF,
    )

    # R3B-3: non-capital province & Sardegna historic province recognized as municipality segment
    assert _is_municipality_segment("Bergamo", ZOGNO_REF)
    assert _is_municipality_segment("Sassari", OLBIA_REF)
    street_z, civic_z = _extract_street_and_civic_from_text(
        "VIA ROMA, 10, Zogno, Bergamo, Lombardia", ZOGNO_REF
    )
    assert street_z == "VIA ROMA"
    assert civic_z == CivicKey("10")

    # R3B-4: Stage 3 must match "Milano, VIA TORINO, 2, 20123, MI" (no matched_via_prefix drop)
    s3 = _select_stage3_civic(
        [{"text": "Milano, VIA TORINO, 2, 20123, MI", "magicKey": "MK_2"}],
        CivicKey("2"),
        "Milano, VIA TORINO",
        "VIA TORINO",
        MILANO_REF,
    )
    assert s3 is not None
    assert s3["magicKey"] == "MK_2"

    # R3B-5: 2-part non-muni with trailing standalone CAP pops CAP when prefix has civic
    street_m, civic_m = _extract_street_and_civic_from_text(
        "VIA TORINO 2, 20123, Milano, MI", MILANO_REF
    )
    assert street_m == "VIA TORINO"
    assert civic_m == CivicKey("2")


def test_r4cr3_none_municipality_not_treated_as_null_sentinel() -> None:
    """R4-CR3: real Italian municipality 'None' (001168, TO) must not be stripped as null."""
    from fibra_italia_mcp.sources.agcom import _candidate_matches_municipality, _clean_place_name

    assert _clean_place_name("None") == "None"
    assert _clean_place_name("none") == "none"
    for sentinel in (None, True, False, "", "   ", "-", "--", "\u2014", "\u2013"):
        assert _clean_place_name(sentinel) is None

    none_to_ref = make_municipality(
        codice_istat="001168",
        comune="None",
        provincia="Torino",
        sigla_provincia="TO",
        regione="Piemonte",
        codice_regione="01",
        codice_catastale="F931",
    )

    # Positive: City="None" with address omitting the city name must match None (001168, TO)
    assert _candidate_matches_municipality(
        {"address": "VIA ROMA, 1", "attributes": {"City": "None", "Subregion": "Torino"}},
        none_to_ref,
    )
    # Cross-city negative: City="None" must NOT match Milano even when address contains "Milano"
    assert not _candidate_matches_municipality(
        {"address": "VIA ROMA, 1, Milano", "attributes": {"City": "None"}},
        MILANO_REF,
    )
    assert not _candidate_matches_municipality(
        {"address": "VIA ROMA, 1", "attributes": {"City": "None"}},
        MILANO_REF,
    )


async def test_r3b8_r3d7_agcom_no_pending_pin_none_tech_and_error_branches(
    tmp_path: Path,
) -> None:
    """R3B-8 & R3D-7: no _pending_parsed pin; NONE tech, empty features, missing grid/coords."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                # Case 1: NONE technology (no FTTH, no FTTC, 0 FWA) + 3857 coordinates
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI), VIA VUOTA", "magicKey": "S"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA VUOTA, 1", "magicKey": "C"}]},
                ),
                # Case 2: Both grid_id and spatial retry return empty features -> not_found
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI), VIA ZERO", "magicKey": "S"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA ZERO, 3", "magicKey": "C"}]},
                ),
                # Case 3: Candidate lacks both grid_id and valid coordinates -> not_found
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI), VIA NULLA", "magicKey": "S"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA NULLA, 4", "magicKey": "C"}]},
                ),
                # Case 4: Stage 1 miss -> not_found
                httpx.Response(200, json={"suggestions": []}),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "address": "Milano (MI), VIA VUOTA, 1",
                                "location": {"x": 1022859.0, "y": 5694726.0},
                                "attributes": {"City": "Milano", "Subregion": "MI"},
                            }
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "address": "Milano (MI), VIA ZERO, 3",
                                "location": {"x": 9.18, "y": 45.46},
                                "attributes": {
                                    "City": "Milano",
                                    "Subregion": "MI",
                                    "key_str_grid_20": "GRID_EMPTY",
                                },
                            }
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "address": "Milano (MI), VIA NULLA, 4",
                                "location": {"x": 0.0, "y": 0.0},
                                "attributes": {"City": "Milano", "Subregion": "MI"},
                            }
                        ]
                    },
                ),
            ]
        )
        seen_3857: list[str] = []

        def _grid_handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params.items())
            if params.get("inSR") == "3857":
                seen_3857.append("3857")
                return httpx.Response(
                    200,
                    json={
                        "features": [
                            {
                                "attributes": {
                                    "key_str_grid_20": "20MN_NONE",
                                    "ftth_best": "-",
                                    "fttc_best": "-",
                                    "n_infrastrutture_totali_fwa": "0",
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"features": []})

        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            assert not hasattr(agcom, "_pending_parsed")

            r_none = await agcom.check_address(MILANO_REF, "Via Vuota", CivicKey("1"))
            assert r_none.status == "ok"
            assert r_none.ftth_status == "unavailable"
            assert r_none.best_technology == "NONE"
            assert r_none.max_download_mbps is None
            # R4B-1: EPSG:3857 Milano meters (1022859, 5694726) now convert cleanly to WGS84!
            assert r_none.coordinates is not None
            assert r_none.coordinates.lat == pytest.approx(45.4637, abs=0.01)
            assert r_none.coordinates.lon == pytest.approx(9.1885, abs=0.01)
            assert seen_3857 == ["3857"]

            r_empty = await agcom.check_address(MILANO_REF, "Via Zero", CivicKey("3"))
            assert r_empty.status == "not_found"
            assert r_empty.grid_20m_id == "GRID_EMPTY"

            r_noloc = await agcom.check_address(MILANO_REF, "Via Nulla", CivicKey("4"))
            assert r_noloc.status == "not_found"

            r_s1 = await agcom.check_address(MILANO_REF, "Via Assente", CivicKey("5"))
            assert r_s1.status == "not_found"


async def test_r3d7_agcom_municipal_not_found_and_corrupt_header_error(tmp_path: Path) -> None:
    """R3D-7: municipal CSV not_found for unknown comune and error for corrupt header CSV."""
    search_payload = {
        "total": 1,
        "start": 1,
        "num": 100,
        "nextStart": -1,
        "results": [{"id": "csv_ok", "type": "CSV", "title": "Reportistica 260930 Comuni"}],
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=search_payload)
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="csv_ok")).mock(
            return_value=httpx.Response(200, content=SAMPLE_AGCOM_CSV.encode("utf-8"))
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "ok"))
            nf = await agcom.get_municipality_stats(ROMA_REF)
            assert nf.status == "not_found"
            assert nf.data_date == "2026-09-30"
            assert not hasattr(agcom, "_pending_parsed")

    with respx.mock(assert_all_called=True) as mock:
        mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=search_payload)
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="csv_ok")).mock(
            return_value=httpx.Response(200, content=b"col1;col2\n1;2\n")
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "bad"))
            err = await agcom.get_municipality_stats(MILANO_REF)
            assert err.status == "error"
            assert err.error is not None
            assert "missing required columns" in err.error.lower()


async def test_r4b1_agcom_stage4_outsr_4326_spatial_ref_and_3857_wgs84_fallback(
    tmp_path: Path,
) -> None:
    """R4B-1: Stage 4 requests outSR=4326, propagates wkid, converts EPSG:3857/102100 to WGS84."""
    from urllib.parse import parse_qs

    stage4_forms: list[dict[str, list[str]]] = []
    grid_params_seen: list[dict[str, str]] = []

    def _find_handler(request: httpx.Request) -> httpx.Response:
        stage4_forms.append(parse_qs(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "spatialReference": {"wkid": 102100, "latestWkid": 3857},
                "candidates": [
                    {
                        "address": "Milano (MI), VIA TORINO, 2",
                        "score": 100,
                        "location": {"x": 1022859.0, "y": 5694726.0},
                        "attributes": {"City": "Milano", "Subregion": "MI"},
                    }
                ],
            },
        )

    def _grid_handler(request: httpx.Request) -> httpx.Response:
        grid_params_seen.append(dict(request.url.params.items()))
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "attributes": {
                            "key_str_grid_20": "20MN_3857",
                            "ftth_best": "300 - 10 Giga [FTTH]",
                            "fttc_best": "-",
                            "infrastruttura_ftthb_all": "FiberCop",
                            "n_infrastrutture_totali_fwa": "0",
                        }
                    }
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "S"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "C"}]},
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(side_effect=_find_handler)
        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert stage4_forms[0].get("outSR") == ["4326"]
    assert grid_params_seen[0]["inSR"] == "3857"
    assert res.status == "ok"
    assert res.coordinates is not None
    assert res.coordinates.lat == pytest.approx(45.4637, abs=0.01)
    assert res.coordinates.lon == pytest.approx(9.1885, abs=0.01)


def test_r4b2_r4b4_r4b9_agcom_strict_civic_corrupt_meta_and_absent_tech_values() -> None:
    """R4B-2, R4B-4, R4B-9: reject street/city centroid, strip corrupt meta, reject bool/0 tech."""
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_street_and_civic,
        _clean_dash,
        _unpack_agcom_csv_bundle,
    )

    # R4B-2: street centroid (no civic) and city centroid (no street/civic) MUST return False
    street_centroid = {
        "address": "Milano (MI), VIA TORINO",
        "attributes": {"City": "Milano", "StAddr": "VIA TORINO"},
    }
    city_centroid = {
        "address": "Milano (MI)",
        "attributes": {"City": "Milano"},
    }
    empty_cand: dict[str, object] = {"address": "", "attributes": {}}
    assert not _candidate_matches_street_and_civic(
        street_centroid, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
    )
    assert not _candidate_matches_street_and_civic(
        city_centroid, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
    )
    assert not _candidate_matches_street_and_civic(
        empty_cand, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
    )

    # R4B-4 & R5B-12: corrupt JSON or non-dict #AGCOM_META: strips header & returns {} (not None)
    corrupt_bundle = b"#AGCOM_META:{not-valid-json\n" + SAMPLE_AGCOM_CSV.encode("utf-8")
    meta1, body1 = _unpack_agcom_csv_bundle(corrupt_bundle)
    assert meta1 == {}
    assert body1 == SAMPLE_AGCOM_CSV.encode("utf-8")

    nondict_bundle = b'#AGCOM_META:["list",1]\n' + SAMPLE_AGCOM_CSV.encode("utf-8")
    meta2, body2 = _unpack_agcom_csv_bundle(nondict_bundle)
    assert meta2 == {}
    assert body2 == SAMPLE_AGCOM_CSV.encode("utf-8")

    # R4B-9: _clean_dash rejects bools; _clean_tech_best rejects bool/0/0.0/no/assente
    from fibra_italia_mcp.sources.agcom import _clean_tech_best

    assert _clean_dash(True) is None
    assert _clean_dash(False) is None
    for absent in (True, False, 0, 0.0, "0", "0.0", "no", "NO", "Assente", "ASSENTE"):
        assert _clean_tech_best(absent) is None
    assert _clean_tech_best("300 - 10 Giga [FTTH]") == "300 - 10 Giga [FTTH]"


async def test_r4b9_r4b13_r4c2_r4c3_r4b8_agcom_absent_tech_scoring_guards_and_sanitized_errors(
    tmp_path: Path,
) -> None:
    """R4B-8, R4B-9, R4B-13, R4C-2, R4C-3: absent tech tokens, highest score, dict/nextStart/id."""
    from fibra_italia_mcp.cache import CachedDatasetLoader

    # 1. R4B-9 + R4B-13: non-dict skipped, highest score wins, "0"/"assente" treated as absent
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            "bad-item",
                            123,
                            {"text": "Milano (MI)", "magicKey": "M"},
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            None,
                            {"text": "Milano (MI), VIA TORINO", "magicKey": "S"},
                        ]
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "suggestions": [
                            ["bad"],
                            {"text": "Milano (MI), VIA TORINO, 2", "magicKey": "C"},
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
                        "not-a-dict",
                        {
                            "address": "Milano (MI), VIA TORINO, 2",
                            "score": 82.5,
                            "location": {"x": 9.18, "y": 45.46},
                            "attributes": {
                                "City": "Milano",
                                "Subregion": "MI",
                                "key_str_grid_20": "LOW_SCORE_GRID",
                            },
                        },
                        {
                            "address": "Milano (MI), VIA TORINO, 2",
                            "score": 99.0,
                            "location": {"x": 9.1885, "y": 45.4637},
                            "attributes": {
                                "City": "Milano",
                                "Subregion": "MI",
                                "key_str_grid_20": "HIGH_SCORE_GRID",
                            },
                        },
                    ]
                },
            )
        )
        grid_where_seen: list[str] = []

        def _grid_handler(request: httpx.Request) -> httpx.Response:
            grid_where_seen.append(str(request.url.params.get("where", "")))
            return httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "HIGH_SCORE_GRID",
                                "ftth_best": "0",
                                "fttc_best": "Assente",
                                "infrastruttura_ftthb_all": "-",
                                "n_infrastrutture_totali_fwa": "0",
                            }
                        }
                    ]
                },
            )

        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)

        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "score"))
            assert isinstance(agcom._municipal_loader, CachedDatasetLoader)
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert grid_where_seen == ["key_str_grid_20='HIGH_SCORE_GRID'"]
    assert res.status == "ok"
    assert res.ftth_status == "unavailable"
    assert res.best_technology == "NONE"
    assert res.details["ftth_best"] is None
    assert res.details["fttc_best"] is None

    # 2. R4B-13 & R4C-2: discovery rejects bool/non-advancing nextStart, non-dicts, unsafe id
    with respx.mock(assert_all_called=True) as mock:
        search_route = mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "nextStart": True,  # bool must be rejected (not treated as int 1!)
                    "results": [
                        "bad-item",
                        {
                            "id": "../escape",
                            "type": "CSV",
                            "title": "Reportistica 261231 Comuni",
                        },
                        {
                            "id": "safe_item_260930",
                            "type": "CSV",
                            "title": "Reportistica 260930 Comuni",
                        },
                    ],
                },
            )
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="safe_item_260930")).mock(
            return_value=httpx.Response(200, content=SAMPLE_AGCOM_CSV.encode("utf-8"))
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "disc"))
            stats = await agcom.get_municipality_stats(MILANO_REF)

    assert search_route.call_count == 1
    assert stats.status == "ok"
    assert stats.data_date == "2026-09-30"

    # Non-advancing nextStart == 1 must stop immediately (no infinite loop / duplicate pages)
    with respx.mock(assert_all_called=True) as mock:
        stalled_route = mock.get(AGCOM_ARCGIS_SEARCH_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "nextStart": 1,
                    "results": [
                        {
                            "id": "safe_item_260930",
                            "type": "CSV",
                            "title": "Reportistica 260930 Comuni",
                        }
                    ],
                },
            )
        )
        mock.get(AGCOM_ARCGIS_ITEM_DATA_URL.format(item_id="safe_item_260930")).mock(
            return_value=httpx.Response(200, content=SAMPLE_AGCOM_CSV.encode("utf-8"))
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "stalled"))
            stats_stalled = await agcom.get_municipality_stats(MILANO_REF)

    assert stalled_route.call_count == 1
    assert stats_stalled.status == "ok"

    # 3. R4C-3: sanitized URL-free errors for HTTPStatusError, httpx.TimeoutException, TimeoutError
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(502),
                httpx.ReadTimeout("timed out reading https://geo3.agcom.it/secret?x=1"),
                TimeoutError("outer timeout"),
            ]
        )
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "err"))
            e_http = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
            e_httpx_to = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))
            e_asyncio_to = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert e_http.status == "error"
    assert e_http.error == "AGCOM Visura HTTP error 502"
    assert "http://" not in e_http.error
    assert "https://" not in e_http.error
    assert e_httpx_to.status == "error"
    assert e_httpx_to.error == "AGCOM Visura request timed out (ReadTimeout)"
    assert "https://" not in e_httpx_to.error
    assert e_asyncio_to.status == "error"
    assert e_asyncio_to.error is not None
    assert "timed out" in e_asyncio_to.error.lower()


def test_r5b5_r5b6_r5c1_r5c5_agcom_cleaners_stage2_comma_filter_and_exports() -> None:
    """R5B-5, R5B-6, R5C-1, R5C-5: strict scalar cleaners, stage2 comma filter, exports/cleanup."""
    from fibra_italia_mcp.sources import agcom as agcom_mod
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_municipality,
        _clean_dash,
        _clean_place_name,
        _clean_subregion_name,
        _clean_tech_best,
        _extract_street_from_stage2,
    )

    # R5C-1 & R5C-5
    assert "AGCOM_MAX_DISCOVERY_PAGES" in agcom_mod.__all__
    assert not hasattr(agcom_mod, "_parse_italian_pct")
    assert not hasattr(agcom_mod, "_parse_italian_int")

    # R5B-5: reject bool/dict/list/NaN/inf in _clean_dash and _clean_place_name
    for invalid in (True, False, {}, {"a": 1}, [], [1], float("nan"), float("inf"), float("-inf")):
        assert _clean_dash(invalid) is None
        assert _clean_place_name(invalid) is None

    # R5B-5: _clean_place_name rejects null/n/a/na case-insensitively while preserving "None" (TO)
    for sentinel in ("null", "NULL", "n/a", "N/A", "na", "NA", "-", "--"):
        assert _clean_place_name(sentinel) is None
    assert _clean_place_name("None") == "None"
    assert _clean_place_name("none") == "none"

    # CR-1: _clean_subregion_name preserves exact uppercase Napoli sigla "NA" while rejecting
    # lowercase/placeholder sentinels; _candidate_matches_municipality checks Napoli vs Milano
    assert _clean_subregion_name("NA") == "NA"
    assert _clean_subregion_name(" NA ") == "NA"
    assert _clean_subregion_name("na") is None
    assert _clean_subregion_name("N/A") is None
    napoli_ref = make_municipality(
        codice_istat="063049",
        comune="Napoli",
        provincia="Napoli",
        sigla_provincia="NA",
        regione="Campania",
        codice_regione="15",
        codice_catastale="F839",
    )
    napoli_cand: dict[str, object] = {
        "address": "Napoli (NA), VIA TOLEDO, 10",
        "attributes": {"City": "Napoli", "Subregion": "NA"},
    }
    assert _candidate_matches_municipality(napoli_cand, napoli_ref)
    assert not _candidate_matches_municipality(napoli_cand, MILANO_REF)
    # Also ensure Subregion="NA" actively rejects a same-city Milano candidate (not dropped as None)
    assert not _candidate_matches_municipality(
        {
            "address": "Milano, VIA TORINO, 2",
            "attributes": {"City": "Milano", "Subregion": "NA"},
        },
        MILANO_REF,
    )

    # R5B-5: _clean_tech_best rejects na/false/zero-valued numbers & non-finite/containers
    for absent in (
        "na",
        "NA",
        "false",
        "FALSE",
        "0",
        "0.0",
        "0,0",
        "0.00",
        "-0.0",
        "00",
        0,
        0.0,
        float("nan"),
        float("inf"),
        {},
        [],
    ):
        assert _clean_tech_best(absent) is None
    assert _clean_tech_best("300 - 10 Giga [FTTH]") == "300 - 10 Giga [FTTH]"
    assert _clean_tech_best("1000") == "1000"

    # R5B-6 & R5D-9: _extract_street_from_stage2 filters muni/sigla/CAP when ',' in remainder
    assert (
        _extract_street_from_stage2("Milano, VIA TORINO, 20123, MI", "Milano", MILANO_REF)
        == "VIA TORINO"
    )
    assert (
        _extract_street_from_stage2(
            "Milano (MI), VIA TORINO, Milano, 20123", "Milano (MI)", MILANO_REF
        )
        == "VIA TORINO"
    )
    assert _extract_street_from_stage2("Milano, Milano, MI", "Milano", MILANO_REF) == "Milano, MI"
    assert (
        _extract_street_from_stage2("VIA TORINO, 20123, Milano (MI)", "Other", MILANO_REF)
        == "VIA TORINO"
    )


async def test_r5b7_r5b12_agcom_sequential_fallbacks_and_corrupt_bundle_no_legacy_meta(
    tmp_path: Path,
) -> None:
    """R5B-7 & R5B-12: sequential grid_id/address fallbacks; corrupt bundle ignores legacy meta."""
    from fibra_italia_mcp.sources.agcom import (
        _candidate_matches_municipality,
        _candidate_matches_street_and_civic,
    )

    # R5B-7: placeholder/bool/empty-HTML address does NOT short-circuit valid Match_addr
    for bad_addr in ("-", "N/A", "   ", True, "<br>Affidabilita 100"):
        cand: dict[str, object] = {
            "address": bad_addr,
            "attributes": {"Match_addr": "Milano (MI), VIA TORINO, 2, 20123, MI"},
        }
        assert _candidate_matches_municipality(cand, MILANO_REF)
        assert _candidate_matches_street_and_civic(
            cand, "Via Torino", "VIA TORINO", CivicKey("2"), MILANO_REF
        )

    # R5B-7: placeholder/unsafe/bool grid_id does NOT short-circuit valid fallback grid_id
    with respx.mock(assert_all_called=True) as mock:
        mock.post(AGCOM_SUGGEST_URL).mock(
            side_effect=[
                httpx.Response(
                    200, json={"suggestions": [{"text": "Milano (MI)", "magicKey": "M"}]}
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO", "magicKey": "S"}]},
                ),
                httpx.Response(
                    200,
                    json={"suggestions": [{"text": "Milano (MI), VIA TORINO, 2", "magicKey": "C"}]},
                ),
            ]
        )
        mock.post(AGCOM_FIND_CANDIDATES_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "address": "-",
                            "score": 100,
                            "location": {"x": 9.1885, "y": 45.4637},
                            "attributes": {
                                "Match_addr": "Milano (MI), VIA TORINO, 2, 20123, MI",
                                "City": "Milano",
                                "Subregion": "MI",
                                "AgcomIds": {"gridid_20m": "../bad'grid"},
                                "Identificativo cella 20 metri": "N/A",
                                "key_str_grid_20": "VALID_FALLBACK_GRID",
                            },
                        }
                    ]
                },
            )
        )
        grid_where_seen: list[str] = []

        def _grid_handler(request: httpx.Request) -> httpx.Response:
            grid_where_seen.append(str(request.url.params.get("where", "")))
            return httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {
                                "key_str_grid_20": "VALID_FALLBACK_GRID",
                                "ftth_best": "300 - 10 Giga [FTTH]",
                                "infrastruttura_ftthb_all": "Open Fiber",
                            }
                        }
                    ]
                },
            )

        mock.get(AGCOM_GRID20_QUERY_URL).mock(side_effect=_grid_handler)
        async with create_stateless_client() as client:
            agcom = AgcomClient(client, DiskCache(tmp_path / "grid"))
            res = await agcom.check_address(MILANO_REF, "Via Torino", CivicKey("2"))

    assert grid_where_seen == ["key_str_grid_20='VALID_FALLBACK_GRID'"]
    assert res.status == "ok"
    assert res.grid_20m_id == "VALID_FALLBACK_GRID"

    # R5B-12: corrupt #AGCOM_META: bundle must NOT fall back to outdated legacy sidecar meta
    cache = DiskCache(tmp_path / "meta")
    cache.put(
        "agcom_reportistica_comuni_meta.json",
        json.dumps({"title": "Reportistica 200101 Comuni", "data_date": "2020-01-01"}).encode(),
    )
    cache.put(
        "agcom_reportistica_comuni.csv",
        b"#AGCOM_META:{corrupt-json\n" + SAMPLE_AGCOM_CSV.encode("utf-8"),
    )
    async with create_stateless_client() as client:
        agcom_meta = AgcomClient(client, cache)
        stats = await agcom_meta.get_municipality_stats(MILANO_REF)
    assert stats.status == "ok"
    assert stats.data_date is None
    assert stats.dataset_title is None
