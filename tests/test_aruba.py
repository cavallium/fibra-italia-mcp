"""Unit tests for the Aruba Connectivity live commercial civic adapter."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import respx

from fibra_italia_mcp.cache import TTLLRUCache
from fibra_italia_mcp.models import CivicSourceResult, MunicipalityRef
from fibra_italia_mcp.normalization import CivicKey
from fibra_italia_mcp.sources.aruba import (
    ARUBA_API_BASE,
    ARUBA_INIT_URL,
    ArubaCacheKey,
    ArubaClient,
)
from tests.conftest import (
    BOLZANO_REF as BOLZANO,
)
from tests.conftest import (
    FIRENZE_REF as FIRENZE,
)
from tests.conftest import (
    MILANO_REF as MILANO,
)
from tests.conftest import (
    OLBIA_REF as OLBIA_2026,
)
from tests.conftest import (
    ROMA_REF as ROMA,
)
from tests.conftest import (
    ZOGNO_REF as ZOGNO,
)
from tests.conftest import (
    make_municipality,
)

CASTRO_BG = make_municipality(
    codice_istat="016065",
    comune="Castro",
    provincia="Bergamo",
    sigla_provincia="BG",
    regione="Lombardia",
    codice_regione="03",
    codice_catastale="C337",
)


def _mock_5step_aruba(
    router: respx.MockRouter,
    *,
    cities: list[dict[str, Any]],
    addresses: list[dict[str, Any]],
    house_numbers: list[dict[str, Any]],
    availability: dict[str, Any],
    catalog: dict[str, Any] | None = None,
    session_cookie: str = "sess_abc123",
) -> None:
    router.get(ARUBA_INIT_URL).mock(
        return_value=httpx.Response(
            200,
            text="<html>Aruba Connectivity</html>",
            headers={"Set-Cookie": f"cookiesession1={session_cookie}; Path=/"},
        )
    )
    router.get(f"{ARUBA_API_BASE}/GetCities").mock(return_value=httpx.Response(200, json=cities))
    router.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
        return_value=httpx.Response(200, json=addresses)
    )
    router.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(
        return_value=httpx.Response(200, json=house_numbers)
    )
    router.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
        return_value=httpx.Response(200, json=availability)
    )
    if catalog is not None:
        router.post(f"{ARUBA_API_BASE}/GetCatalog").mock(
            return_value=httpx.Response(200, json=catalog)
        )


class TestArubaFiveStepFlow:
    @respx.mock
    async def test_of_ftth_ab_xgspon_10g(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "15146",
                    "CityName": "MILANO",
                    "CityNameDisplay": "MILANO (MI)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_MI_TORINO",
                    "AddressName": "VIA TORINO",
                    "Descriptor": "STREET_DESC_TORINO",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100004404475",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_2",
                },
                {
                    "HouseNumberCode": "380100004404476",
                    "HouseNumberName": "2/A",
                    "IsExactMatch": False,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_2A",
                },
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_ADDR_DATA_MI",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_AB_XGSPON",
                            "ClusterTechnologyVariantCode": "OF_FTTH_XGSPON",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": 10000,
                                "EstimatedDownload": None,
                                "EstimatedUpload": None,
                            },
                        },
                        "AvailableAddons": [
                            {"Code": "FIBER_ADDON_DOWNLOAD10G_UP2500"},
                        ],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")

        assert isinstance(result, CivicSourceResult)
        assert result.source == "aruba_live"
        assert result.source_kind == "live_commercial"
        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert result.wholesalers == ["Open Fiber"]
        assert result.max_download_mbps == 10000.0
        assert result.max_upload_mbps == 2500.0
        assert result.egon_id == "380100004404475"
        assert result.details["provider_code"] == "OF"
        assert result.details["technology_variant_code"] == "OF_FTTH_AB_XGSPON"
        assert result.details["availability_area_code"] == "AB"

        # Verify required Aruba headers and payloads were sent
        avail_call = respx.calls[-2].request
        assert avail_call.headers["referer"] == "https://cart.aruba.it/Connectivity"
        assert avail_call.headers["origin"] == "https://cart.aruba.it"
        assert json.loads(avail_call.content) == {
            "streetDescriptor": "STREET_DESC_TORINO",
            "numberDescriptor": "NUM_DESC_2",
        }
        cat_call = respx.calls[-1].request
        assert json.loads(cat_call.content) == {"ActivationAddressData": "ENC_ADDR_DATA_MI"}

    @respx.mock
    async def test_of_ftth_i1g_2500_1000(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "16246",
                    "CityName": "ZOGNO",
                    "CityNameDisplay": "ZOGNO (BG)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_ZOGNO_RIPA",
                    "AddressName": "VIA RIPA",
                    "Descriptor": "STREET_DESC_RIPA",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100016217155",
                    "HouseNumberName": "1",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_1",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_ADDR_RIPA",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "I1G",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_I1G",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": None,
                                "EstimatedDownload": None,
                                "EstimatedUpload": None,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Ripa", "1")

        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert result.wholesalers == ["Open Fiber"]
        assert result.max_download_mbps == 2500.0
        assert result.max_upload_mbps == 1000.0
        assert result.egon_id == "380100016217155"
        assert result.details["availability_area_code"] == "I1G"
        assert result.details["technology_variant_code"] == "OF_FTTH_I1G"

    @respx.mock
    async def test_fw_ftth_canonicalizes_to_fibercop(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "58091",
                    "CityName": "ROMA",
                    "CityNameDisplay": "ROMA (RM)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_RM_CORSO",
                    "AddressName": "VIA DEL CORSO",
                    "Descriptor": "STREET_DESC_CORSO",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100011551849",
                    "HouseNumberName": "100",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_100",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_ADDR_ROMA",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "FW_FTTH",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": 0,
                                "EstimatedDownload": None,
                                "EstimatedUpload": None,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ROMA, "Via del Corso", "100")

        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert result.wholesalers == ["FiberCop"]
        assert result.max_download_mbps == 2500.0
        assert result.max_upload_mbps == 1000.0
        assert result.egon_id == "380100011551849"
        assert result.details["provider_code"] == "FW"
        assert result.details["technology_variant_code"] == "FW_FTTH"

    @respx.mock
    async def test_fw_vula_evdsl_fttc_with_estimated_speeds(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "16246",
                    "CityName": "ZOGNO",
                    "CityNameDisplay": "ZOGNO (BG)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_ZOGNO_ROMA",
                    "AddressName": "VIA ROMA",
                    "Descriptor": "STREET_DESC_ROMA",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100034970353",
                    "HouseNumberName": "1",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_1",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTC",
                "AddressData": "ENC_ADDR_ZOGNO_FTTC",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTC",
                            "TechnologyVariantCode": "FW_VULA_EVDSL",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 200,
                                "MaxStandardUpload": 20,
                                "MaxOptionalDownload": None,
                                "EstimatedDownload": 134.11,
                                "EstimatedUpload": 20.0,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Roma", "1")

        assert result.status == "ok"
        assert result.ftth_status == "unavailable"
        assert result.best_technology == "FTTC"
        assert result.wholesalers == []
        assert result.max_download_mbps == 200.0
        assert result.max_upload_mbps == 20.0
        assert result.estimated_download_mbps == pytest.approx(134.11)
        assert result.estimated_upload_mbps == pytest.approx(20.0)
        assert result.egon_id == "380100034970353"

    @respx.mock
    async def test_is_available_false_skips_catalog(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "16246",
                    "CityName": "ZOGNO",
                    "CityNameDisplay": "ZOGNO (BG)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_ZOGNO_MONTE",
                    "AddressName": "VIA MONTE",
                    "Descriptor": "STREET_DESC_MONTE",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100099999999",
                    "HouseNumberName": "99",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_99",
                }
            ],
            availability={
                "IsAvailable": False,
                "TechnologyCode": None,
                "AddressData": None,
                "IsOnPianetaFibra": False,
            },
            catalog=None,
        )
        catalog_route = respx.post(f"{ARUBA_API_BASE}/GetCatalog").mock(
            return_value=httpx.Response(500)
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Monte", "99")

        assert result.status == "ok"
        assert result.ftth_status == "unavailable"
        assert result.best_technology == "NONE"
        assert result.wholesalers == []
        assert result.max_download_mbps is None
        assert result.max_upload_mbps is None
        assert result.egon_id == "380100099999999"
        assert not catalog_route.called


class TestArubaMatchingAndSafety:
    @respx.mock
    async def test_sardegna_sigla_fallback_accepts_historic_ss_and_rejects_wrong_region(
        self,
    ) -> None:
        # Aruba still displays OLBIA (SS) while 2026 ISTAT has OLBIA (OT)
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "90047",
                    "CityName": "OLBIA",
                    "CityNameDisplay": "OLBIA (SS)",
                },
                {
                    "CityCode": "99999",
                    "CityName": "OLBIA",
                    "CityNameDisplay": "OLBIA (MI)",
                },
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_OLBIA_UMBERTO",
                    "AddressName": "CORSO UMBERTO",
                    "Descriptor": "STREET_DESC_UMBERTO",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100055555555",
                    "HouseNumberName": "10",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_DESC_10",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_OLBIA",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_AB",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": None,
                            },
                        }
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(OLBIA_2026, "Corso Umberto", "10")

        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.wholesalers == ["Open Fiber"]
        assert result.egon_id == "380100055555555"

        addr_calls = [c for c in respx.calls if c.request.url.path.endswith("/GetAddresses")]
        assert len(addr_calls) == 1
        assert addr_calls[0].request.url.params["cityCode"] == "90047"

    @respx.mock
    async def test_wrong_region_homonym_rejected(self) -> None:
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "75096",
                        "CityName": "CASTRO",
                        "CityNameDisplay": "CASTRO (LE)",
                    }
                ],
            )
        )

        client = ArubaClient()
        result = await client.check_address(CASTRO_BG, "Via Roma", "1")

        assert result.status == "not_found"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"

    @respx.mock
    async def test_exact_3tuple_civic_color_rejection_10_rosso_vs_10(self) -> None:
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "15146",
                        "CityName": "MILANO",
                        "CityNameDisplay": "MILANO (MI)",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_1",
                        "AddressName": "VIA TORINO",
                        "Descriptor": "STREET_DESC_1",
                    }
                ],
            )
        )
        # Upstream returns plain "10" and "10/A", NEVER "10/R" / "10 rosso"
        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "HouseNumberCode": "380100000000010",
                        "HouseNumberName": "10",
                        "IsExactMatch": True,
                        "IsRealAddress": True,
                        "Descriptor": "NUM_10",
                    },
                    {
                        "HouseNumberCode": "380100000000011",
                        "HouseNumberName": "10/A",
                        "IsExactMatch": False,
                        "IsRealAddress": True,
                        "Descriptor": "NUM_10A",
                    },
                ],
            )
        )
        avail_route = respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(200, json={"IsAvailable": True})
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "10 rosso")

        assert result.status == "not_found"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.egon_id is None
        assert not avail_route.called

    @respx.mock
    async def test_civic_color_10_rosso_matches_upstream_10_slash_r(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "15146",
                    "CityName": "MILANO",
                    "CityNameDisplay": "MILANO (MI)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_1",
                    "AddressName": "VIA TORINO",
                    "Descriptor": "STREET_DESC_1",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100000000010",
                    "HouseNumberName": "10",
                    "IsExactMatch": False,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_10",
                },
                {
                    "HouseNumberCode": "380100000000019",
                    "HouseNumberName": "10/R",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "NUM_10R",
                },
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_10R",
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_AB",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                            },
                        }
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "10 rosso")
        assert result.status == "ok"
        assert result.egon_id == "380100000000019"

    async def test_concurrent_isolated_cookie_jars_zero_cross_contamination(self) -> None:
        """Two concurrent lookups must get separate cookies and never see each other's cookie."""
        init_counter = 0
        observed_cookies: dict[str, set[str]] = {}
        init_barrier = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal init_counter
            path = request.url.path
            if path == "/Connectivity":
                init_counter += 1
                cookie_val = f"session_{init_counter}"
                if init_counter == 2:
                    init_barrier.set()
                else:
                    # Wait briefly so both sessions overlap in flight simultaneously
                    await asyncio.wait_for(init_barrier.wait(), timeout=2.0)
                return httpx.Response(
                    200,
                    text="ok",
                    headers={"Set-Cookie": f"cookiesession1={cookie_val}; Path=/"},
                )

            cookie_header = request.headers.get("cookie", "")
            if path.endswith("/GetCities"):
                term = request.url.params["term"]
                observed_cookies.setdefault(term, set()).add(cookie_header)
                if term == "Milano":
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "CityCode": "15146",
                                "CityName": "MILANO",
                                "CityNameDisplay": "MILANO (MI)",
                            }
                        ],
                    )
                return httpx.Response(
                    200,
                    json=[
                        {
                            "CityCode": "58091",
                            "CityName": "ROMA",
                            "CityNameDisplay": "ROMA (RM)",
                        }
                    ],
                )
            if path.endswith("/GetAddresses"):
                city_code = request.url.params["cityCode"]
                key = "Milano" if city_code == "15146" else "Roma"
                observed_cookies[key].add(cookie_header)
                street_name = "VIA TORINO" if key == "Milano" else "VIA DEL CORSO"
                return httpx.Response(
                    200,
                    json=[
                        {
                            "AddressCode": f"ADDR_{city_code}",
                            "AddressName": street_name,
                            "Descriptor": f"SD_{city_code}",
                        }
                    ],
                )
            if path.endswith("/GetHouseNumbers"):
                addr_code = request.url.params["addressCode"]
                key = "Milano" if addr_code.endswith("15146") else "Roma"
                observed_cookies[key].add(cookie_header)
                num = "2" if key == "Milano" else "100"
                return httpx.Response(
                    200,
                    json=[
                        {
                            "HouseNumberCode": f"EGON_{key}",
                            "HouseNumberName": num,
                            "IsExactMatch": True,
                            "IsRealAddress": True,
                            "Descriptor": f"ND_{key}",
                        }
                    ],
                )
            if path.endswith("/GetAddressNumberAvailability"):
                body = json.loads(request.content)
                key = "Milano" if body["streetDescriptor"].endswith("15146") else "Roma"
                observed_cookies[key].add(cookie_header)
                return httpx.Response(
                    200,
                    json={"IsAvailable": False, "TechnologyCode": None},
                )
            raise AssertionError(f"Unexpected path: {path}")

        transport = httpx.MockTransport(handler)

        @asynccontextmanager
        async def factory(*, timeout: float = 15.0) -> AsyncIterator[httpx.AsyncClient]:
            client = httpx.AsyncClient(
                transport=transport,
                cookies=httpx.Cookies(),
                timeout=timeout,
            )
            try:
                yield client
            finally:
                await client.aclose()

        aruba = ArubaClient(
            semaphore=asyncio.Semaphore(2),
            timeout=5.0,
            client_factory=factory,
        )
        res_mi, res_rm = await asyncio.gather(
            aruba.check_address(MILANO, "Via Torino", "2"),
            aruba.check_address(ROMA, "Via del Corso", "100"),
        )

        assert res_mi.status == "ok"
        assert res_rm.status == "ok"
        assert len(observed_cookies["Milano"]) == 1
        assert len(observed_cookies["Roma"]) == 1
        cookie_mi = next(iter(observed_cookies["Milano"]))
        cookie_rm = next(iter(observed_cookies["Roma"]))
        assert "cookiesession1=session_" in cookie_mi
        assert "cookiesession1=session_" in cookie_rm
        assert cookie_mi != cookie_rm

    async def test_semaphore_timeout_prevents_indefinite_queueing(self) -> None:
        sem = asyncio.Semaphore(1)
        await sem.acquire()  # Hold the single permit indefinitely

        factory_called = False

        @asynccontextmanager
        async def failing_factory(*, timeout: float = 15.0) -> AsyncIterator[httpx.AsyncClient]:
            nonlocal factory_called
            factory_called = True
            async with httpx.AsyncClient(timeout=timeout) as c:
                yield c

        aruba = ArubaClient(
            semaphore=sem,
            timeout=0.05,
            client_factory=failing_factory,
        )
        result = await aruba.check_address(MILANO, "Via Torino", "2")

        assert result.status == "error"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.error is not None
        assert "timed out" in result.error.lower()
        assert not factory_called
        sem.release()


class TestArubaErrorsAndCaching:
    @respx.mock
    @pytest.mark.parametrize("status_code", [403, 500])
    async def test_http_error_isolated_and_never_cached(self, status_code: int) -> None:
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(status_code))
        cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)

        result = await client.check_address(MILANO, "Via Torino", "2")

        assert result.status == "error"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.error is not None
        assert str(status_code) in result.error
        assert len(cache) == 0

    @respx.mock
    async def test_network_timeout_isolated_and_never_cached(self) -> None:
        respx.get(ARUBA_INIT_URL).mock(side_effect=httpx.ReadTimeout("timed out"))
        cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)

        result = await client.check_address(MILANO, "Via Torino", "2")

        assert result.status == "error"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.error is not None
        assert len(cache) == 0

    @respx.mock
    async def test_ok_and_not_found_are_cached(self) -> None:
        init_route = respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(return_value=httpx.Response(200, json=[]))

        cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)

        r1 = await client.check_address(MILANO, "Via Torino", "2")
        r2 = await client.check_address(MILANO, "Via Torino", "2")

        assert r1.status == "not_found"
        assert r2 == r1
        assert init_route.call_count == 1
        assert len(cache) == 1

    @respx.mock
    async def test_invalid_json_200_isolated_and_not_cached(self) -> None:
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(200, text="<html>Unexpected HTML</html>")
        )
        cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)

        result = await client.check_address(MILANO, "Via Torino", "2")

        assert result.status == "error"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.error is not None
        assert len(cache) == 0

    @respx.mock
    async def test_street_mismatch_same_dug_is_rejected(self) -> None:
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "15146",
                        "CityName": "MILANO",
                        "CityNameDisplay": "MILANO (MI)",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_OTHER",
                        "AddressName": "VIA MILANO",
                        "Descriptor": "STREET_DESC_OTHER",
                    }
                ],
            )
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Roma", "1")

        assert result.status == "not_found"
        assert result.ftth_status == "unknown"

    @respx.mock
    async def test_xgspon_addon_code_alone_selects_10g_2500_profile(self) -> None:
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "15146",
                    "CityName": "MILANO",
                    "CityNameDisplay": "MILANO (MI)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_1",
                    "AddressName": "VIA TORINO",
                    "Descriptor": "SD_1",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100004404475",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_MI",
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "AB",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_AB_XGSPON",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": None,
                            },
                        },
                        "AvailableAddons": ["FIBER_ADDON_DOWNLOAD10G_UP2500"],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "v. Torino", "2")
        assert result.status == "ok"
        assert result.max_download_mbps == 10000.0
        assert result.max_upload_mbps == 2500.0

    @respx.mock
    async def test_live_speed_specification_value_unit_dicts(self) -> None:
        """Regression: live Aruba SpeedSpecification returns {Value, Unit} dicts."""
        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "16246",
                    "CityName": "ZOGNO",
                    "CityNameDisplay": "ZOGNO (BG)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_RIPA",
                    "AddressName": "VIA RIPA",
                    "Descriptor": "SD_RIPA",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100016217155",
                    "HouseNumberName": "1",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_1",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_ZOGNO",
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "AvailabilityAreaCode": "I1G",
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "TechnologyVariantCode": "OF_FTTH_I1G",
                            "SpeedSpecification": {
                                "MaxStandardDownload": {"Value": "2,5", "Unit": "Gbps"},
                                "MaxStandardUpload": {"Value": "1", "Unit": "Gbps"},
                                "MaxOptionalDownload": None,
                                "MaxOptionalUpload": None,
                                "EstimatedDownload": None,
                                "EstimatedUpload": None,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Ripa", "1")
        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.max_download_mbps == 2500.0
        assert result.max_upload_mbps == 1000.0
        assert result.wholesalers == ["Open Fiber"]

    @respx.mock
    @pytest.mark.parametrize(
        ("requested_street", "wrong_candidate"),
        [
            ("Strada Statale 16", "STRADA STATALE 18"),
            ("Via San Marco", "VIA SAN PAOLO"),
            ("Via del Corso", "VIA DEL CAMPO"),
        ],
    )
    async def test_street_token_false_positives_rejected(
        self,
        requested_street: str,
        wrong_candidate: str,
    ) -> None:
        """CR-4: Aruba street selector must reject numeric and stop-particle collisions."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "15146",
                        "CityName": "MILANO",
                        "CityNameDisplay": "MILANO (MI)",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_WRONG",
                        "AddressName": wrong_candidate,
                        "Descriptor": "SD_WRONG",
                    }
                ],
            )
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, requested_street, "10")
        assert result.status == "not_found"
        assert result.ftth_status == "unknown"

    @respx.mock
    @pytest.mark.parametrize("debug_val", ["1", "true", "YES"])
    async def test_debug_env_flag_accepts_truthy_values(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        debug_val: str,
    ) -> None:
        """CD-5: FIBRA_ITALIA_DEBUG recognizes 1/true/yes consistently."""
        monkeypatch.setenv("FIBRA_ITALIA_DEBUG", debug_val)
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(503))

        client = ArubaClient()
        with caplog.at_level("WARNING"):
            result = await client.check_address(MILANO, "Via Torino", "2")

        assert result.status == "error"
        assert any("Milano" in rec.message and "HTTP 503" in rec.message for rec in caplog.records)


class TestArubaRound2Regressions:
    @respx.mock
    async def test_r2b3_synthetic_is_real_address_false_returns_not_found(self) -> None:
        """R2B-3: synthetic IsRealAddress=False house numbers must be rejected as not_found."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "15146",
                        "CityName": "MILANO",
                        "CityNameDisplay": "MILANO (MI)",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_1",
                        "AddressName": "VIA TORINO",
                        "Descriptor": "SD_1",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "HouseNumberCode": "SYNTH_999",
                        "HouseNumberName": "999",
                        "IsExactMatch": True,
                        "IsRealAddress": False,
                        "Descriptor": "NUM_SYNTH_999",
                    }
                ],
            )
        )
        avail_route = respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(200, json={"IsAvailable": False})
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "999")

        assert result.status == "not_found"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert not avail_route.called

    def test_r2b3_select_house_number_ranks_real_ahead_of_exact(self) -> None:
        """R2B-3: real_rank must outrank exact_rank and drop explicit IsRealAddress=False."""
        from fibra_italia_mcp.sources.aruba import _select_house_number

        candidates: list[dict[str, Any]] = [
            {
                "HouseNumberCode": "SYNTH",
                "HouseNumberName": "10",
                "IsExactMatch": True,
                "IsRealAddress": False,
                "Descriptor": "D_SYNTH",
            },
            {
                "HouseNumberCode": "UNSPEC",
                "HouseNumberName": "10",
                "IsExactMatch": True,
                "Descriptor": "D_UNSPEC",
            },
            {
                "HouseNumberCode": "REAL",
                "HouseNumberName": "10",
                "IsExactMatch": False,
                "IsRealAddress": True,
                "Descriptor": "D_REAL",
            },
        ]
        selected = _select_house_number(candidates, CivicKey("10", "", ""))
        assert selected is not None
        assert selected["HouseNumberCode"] == "REAL"

        only_synth = _select_house_number([candidates[0]], CivicKey("10", "", ""))
        assert only_synth is None

    @respx.mock
    async def test_r2d4_pianeta_fibra_redirect_emits_unknown_and_preserves_agcom_ftth(
        self,
    ) -> None:
        """R2D-4: IsAvailable=False + IsOnPianetaFibra=True must not override AGCOM FTTH to no."""
        from fibra_italia_mcp.consensus import compute_consensus

        _mock_5step_aruba(
            respx,
            cities=[
                {
                    "CityCode": "15146",
                    "CityName": "MILANO",
                    "CityNameDisplay": "MILANO (MI)",
                }
            ],
            addresses=[
                {
                    "AddressCode": "ADDR_PALERMO",
                    "AddressName": "VIA PALERMO",
                    "Descriptor": "SD_PALERMO",
                }
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100001112223",
                    "HouseNumberName": "10",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_10",
                }
            ],
            availability={
                "IsAvailable": False,
                "TechnologyCode": None,
                "AddressData": None,
                "IsOnPianetaFibra": True,
                "PianetaFibraOfferCode": "200",
            },
            catalog=None,
        )

        client = ArubaClient()
        aruba_res = await client.check_address(MILANO, "Via Palermo", "10")

        assert aruba_res.status == "ok"
        assert aruba_res.ftth_status == "unknown"
        assert aruba_res.best_technology == "UNKNOWN"
        assert aruba_res.details["is_on_pianeta_fibra"] is True
        assert aruba_res.details["pianeta_fibra_offer_code"] == "200"
        assert any("pianeta fibra" in c.lower() for c in aruba_res.caveats)

        agcom_res = CivicSourceResult(
            source="agcom_visura_20m",
            source_kind="institutional_grid_20m",
            status="ok",
            ftth_status="available",
            best_technology="FTTH",
            wholesalers=["FiberCop"],
            max_download_mbps=1000.0,
        )
        pnrr_res = CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="not_found",
        )
        verdict = compute_consensus(aruba_res, agcom_res, pnrr_res)
        assert verdict.ftth_available == "yes"
        assert verdict.wholesalers == ["FiberCop"]

    @respx.mock
    @pytest.mark.parametrize(
        ("municipality", "city_payload", "input_street", "expected_retry_term", "catalog_street"),
        [
            (
                FIRENZE,
                {"CityCode": "48017", "CityName": "FIRENZE", "CityNameDisplay": "FIRENZE (FI)"},
                "Via dei Calzaiuoli",
                "via calzaiuoli",
                "VIA CALZAIUOLI",
            ),
            (
                ROMA,
                {"CityCode": "58091", "CityName": "ROMA", "CityNameDisplay": "ROMA (RM)"},
                "Via 20 Settembre",
                "via xx settembre",
                "VIA XX SETTEMBRE",
            ),
            (
                MILANO,
                {"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"},
                "P.zza Duomo",
                "piazza duomo",
                "PIAZZA DUOMO",
            ),
        ],
    )
    async def test_r2d5_street_query_variants_retry_on_unmatched_get_addresses(
        self,
        municipality: MunicipalityRef,
        city_payload: dict[str, Any],
        input_street: str,
        expected_retry_term: str,
        catalog_street: str,
    ) -> None:
        """R2D-5 & R2B-17: retry GetAddresses using generate_street_query_variants."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(200, json=[city_payload])
        )

        def _addr_side_effect(request: httpx.Request) -> httpx.Response:
            term = request.url.params.get("term", "").lower()
            if term == expected_retry_term:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "AddressCode": "ADDR_MATCH",
                            "AddressName": catalog_street,
                            "Descriptor": "SD_MATCH",
                        }
                    ],
                )
            return httpx.Response(200, json=[])

        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(side_effect=_addr_side_effect)
        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "HouseNumberCode": "EGON_14",
                        "HouseNumberName": "14",
                        "IsExactMatch": True,
                        "IsRealAddress": True,
                        "Descriptor": "ND_14",
                    }
                ],
            )
        )
        respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(
                200,
                json={"IsAvailable": False, "TechnologyCode": None, "IsOnPianetaFibra": False},
            )
        )

        client = ArubaClient()
        result = await client.check_address(municipality, input_street, "14")
        assert result.status == "ok"
        assert result.egon_id == "EGON_14"

    @respx.mock
    async def test_r2b9_house_number_retries_base_number_when_non_empty_list_unmatched(
        self,
    ) -> None:
        """R2B-9: retry GetHouseNumbers with base_number when _select_house_number returns None."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "48017",
                        "CityName": "FIRENZE",
                        "CityNameDisplay": "FIRENZE (FI)",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_CALZ",
                        "AddressName": "VIA CALZAIUOLI",
                        "Descriptor": "SD_CALZ",
                    }
                ],
            )
        )

        def _house_side_effect(request: httpx.Request) -> httpx.Response:
            term = request.url.params.get("term", "")
            if term == "10r":
                # Non-empty list, but only synthetic or plain 10 (no real 10/R)
                return httpx.Response(
                    200,
                    json=[
                        {
                            "HouseNumberCode": "SYNTH_10R",
                            "HouseNumberName": "10r",
                            "IsExactMatch": True,
                            "IsRealAddress": False,
                            "Descriptor": "ND_SYNTH",
                        }
                    ],
                )
            if term == "10":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "HouseNumberCode": "EGON_10",
                            "HouseNumberName": "10",
                            "IsExactMatch": True,
                            "IsRealAddress": True,
                            "Descriptor": "ND_10",
                        },
                        {
                            "HouseNumberCode": "EGON_10R",
                            "HouseNumberName": "10/R",
                            "IsExactMatch": False,
                            "IsRealAddress": True,
                            "Descriptor": "ND_10R",
                        },
                    ],
                )
            return httpx.Response(200, json=[])

        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(side_effect=_house_side_effect)
        respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(
                200,
                json={"IsAvailable": False, "TechnologyCode": None, "IsOnPianetaFibra": False},
            )
        )

        client = ArubaClient()
        result = await client.check_address(FIRENZE, "Via Calzaiuoli", "10r")
        assert result.status == "ok"
        assert result.egon_id == "EGON_10R"

    @respx.mock
    async def test_r2b10_multiple_plan_configurations_and_optional_speeds(self) -> None:
        """R2B-10: evaluate all PlanConfigurations, aggregate addons/wholesalers, no fake up."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_2",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTC",
                "AddressData": "ENC_MULTI",
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTC",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 200,
                                "MaxStandardUpload": 20,
                            },
                        },
                        "AvailableAddons": [],
                    },
                    {
                        "FiberService": {
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTH",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 1000,
                                "MaxStandardUpload": 300,
                                "MaxOptionalDownload": 2500,
                                "MaxOptionalUpload": 1000,
                            },
                        },
                        "AvailableAddons": [{"Code": "ADDON_A"}],
                    },
                    {
                        "FiberService": {
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 1000,
                                "MaxStandardUpload": 500,
                                "MaxOptionalDownload": 2500,
                                "MaxOptionalUpload": None,
                            },
                        },
                        "AvailableAddons": [{"Code": "ADDON_B"}],
                    },
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert result.wholesalers == ["FiberCop", "Open Fiber"]
        assert result.max_download_mbps == 2500.0
        assert result.max_upload_mbps == 1000.0
        assert result.details["available_addons"] == ["ADDON_A", "ADDON_B"]

    @respx.mock
    async def test_r2b10_10g_optional_without_xgspon_addon_does_not_fabricate_2500_up(
        self,
    ) -> None:
        """R2B-10: default upload to 2500.0 ONLY when _XGSPON_10G_ADDON_CODE is present."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_2",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": "ENC_NO_ADDON",
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "ProviderCode": "OF",
                            "TechnologyCode": "FTTH",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                                "MaxOptionalDownload": 10000,
                                "MaxOptionalUpload": None,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "ok"
        assert result.max_download_mbps == 10000.0
        assert result.max_upload_mbps == 1000.0

    def test_r2b13_to_positive_float_units_thousands_and_non_finite(self) -> None:
        """R2B-13: gb/s, gb units, Italian thousands strings, and finite enforcement."""
        from fibra_italia_mcp.sources.aruba import _to_positive_float

        assert _to_positive_float({"Value": "2,5", "Unit": "gb/s"}) == 2500.0
        assert _to_positive_float({"Value": "10", "Unit": "GB"}) == 10000.0
        assert _to_positive_float("2.500") == 2500.0
        assert _to_positive_float("10.000") == 10000.0
        assert _to_positive_float("1.250,5") == 1250.5
        assert _to_positive_float("0.123") == pytest.approx(0.123)
        assert _to_positive_float("0.500") == pytest.approx(0.5)
        assert _to_positive_float("NaN") is None
        assert _to_positive_float("inf") is None
        assert _to_positive_float("-inf") is None
        assert _to_positive_float(float("nan")) is None
        assert _to_positive_float(float("inf")) is None

    @respx.mock
    async def test_r2b14_bilingual_city_and_unknown_provider_caveat_and_namespaced_cache(
        self,
    ) -> None:
        """R2B-14 & R2B-17: bilingual city, unknown ProviderCode caveat, namespaced cache key."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))

        def _city_side_effect(request: httpx.Request) -> httpx.Response:
            term = request.url.params.get("term", "")
            if "/" in term:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "CityCode": "21008",
                        "CityName": "BOLZANO",
                        "CityNameDisplay": "BOLZANO (BZ)",
                    }
                ],
            )

        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(side_effect=_city_side_effect)
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "AddressCode": "ADDR_MUSEO",
                        "AddressName": "VIA MUSEO",
                        "Descriptor": "SD_MUSEO",
                    }
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "HouseNumberCode": "EGON_43",
                        "HouseNumberName": "43",
                        "IsExactMatch": True,
                        "IsRealAddress": True,
                        "Descriptor": "ND_43",
                    }
                ],
            )
        )
        respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(
                200,
                json={
                    "IsAvailable": True,
                    "TechnologyCode": "FTTH",
                    "AddressData": "ENC_BZ",
                },
            )
        )
        respx.post(f"{ARUBA_API_BASE}/GetCatalog").mock(
            return_value=httpx.Response(
                200,
                json={
                    "PlanConfigurations": [
                        {
                            "FiberService": {
                                "ProviderCode": "ALT_NET",
                                "TechnologyCode": "FTTH",
                                "SpeedSpecification": {
                                    "MaxStandardDownload": 1000,
                                    "MaxStandardUpload": 500,
                                },
                            }
                        }
                    ]
                },
            )
        )

        cache: TTLLRUCache[Any, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)
        result = await client.check_address(BOLZANO, "Via Museo", "43")

        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.wholesalers == []
        assert any("ALT_NET" in c for c in result.caveats)
        expected_key = ("aruba", "021008", "via museo", CivicKey("43", "", ""))
        assert expected_key in cache


class TestArubaRound3Regressions:
    @respx.mock
    @pytest.mark.parametrize(
        "malformed_payload",
        [
            {},
            {"Success": False, "Message": "WAF error"},
            {"IsAvailable": None},
            {"IsAvailable": "true"},
            {"IsAvailable": 0},
        ],
    )
    async def test_r3b6_missing_or_non_bool_is_available_returns_uncached_error(
        self,
        malformed_payload: dict[str, Any],
    ) -> None:
        """R3B-6: HTTP 200 JSON envelopes without boolean IsAvailable must error & not cache."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_2",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability=malformed_payload,
            catalog=None,
        )
        cache: TTLLRUCache[ArubaCacheKey, CivicSourceResult] = TTLLRUCache()
        client = ArubaClient(civic_cache=cache)

        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "error"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.error is not None
        assert "IsAvailable" in result.error
        assert len(cache) == 0

    def test_r3b7_compute_effective_speeds_10g_floor_and_upload_only_boost(self) -> None:
        """R3B-7: preserve 2500M upload floor on 10G addon and keep upload-only optional boosts."""
        from fibra_italia_mcp.sources.aruba import _XGSPON_10G_ADDON_CODE, _compute_effective_speeds

        # 10G addon with lower MaxOptionalUpload must still enforce 2500.0 upload floor
        down, up = _compute_effective_speeds(
            raw_tech="FTTH",
            addon_codes={_XGSPON_10G_ADDON_CODE},
            max_std_down=2500.0,
            max_std_up=1000.0,
            max_opt_down=10000.0,
            max_opt_up=1000.0,
        )
        assert down == 10000.0
        assert up == 2500.0

        # 10G addon with higher optional upload preserves the higher upload
        down, up = _compute_effective_speeds(
            raw_tech="FTTH",
            addon_codes={_XGSPON_10G_ADDON_CODE},
            max_std_down=2500.0,
            max_std_up=1000.0,
            max_opt_down=10000.0,
            max_opt_up=5000.0,
        )
        assert down == 10000.0
        assert up == 5000.0

        # 10G optional download without addon and no upload values must return None (not 0.0)
        down, up = _compute_effective_speeds(
            raw_tech="FTTH",
            addon_codes=set(),
            max_std_down=None,
            max_std_up=None,
            max_opt_down=10000.0,
            max_opt_up=None,
        )
        assert down == 10000.0
        assert up is None

        # Non-10G upload-only optional boost (1000/300 -> 1000/1000) must not be dropped
        down, up = _compute_effective_speeds(
            raw_tech="FTTH",
            addon_codes=set(),
            max_std_down=1000.0,
            max_std_up=300.0,
            max_opt_down=1000.0,
            max_opt_up=1000.0,
        )
        assert down == 1000.0
        assert up == 1000.0

        # Non-10G upload-only boost when MaxOptionalDownload is None
        down, up = _compute_effective_speeds(
            raw_tech="FTTH",
            addon_codes=set(),
            max_std_down=1000.0,
            max_std_up=300.0,
            max_opt_down=None,
            max_opt_up=1000.0,
        )
        assert down == 1000.0
        assert up == 1000.0

    @respx.mock
    async def test_r3b15_house_number_canonical_formatted_retry_and_cap(self) -> None:
        """R3B-15: Step 4 retries canonical formatted civico ('10/A', '10 R') before base."""
        respx.get(ARUBA_INIT_URL).mock(return_value=httpx.Response(200, text="ok"))
        respx.get(f"{ARUBA_API_BASE}/GetCities").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}
                ],
            )
        )
        respx.get(f"{ARUBA_API_BASE}/GetAddresses").mock(
            return_value=httpx.Response(
                200,
                json=[{"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}],
            )
        )

        queried_terms: list[str] = []

        def _house_side_effect(request: httpx.Request) -> httpx.Response:
            term = request.url.params.get("term", "")
            queried_terms.append(term)
            if term == "10/A":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "HouseNumberCode": "EGON_10A",
                            "HouseNumberName": "10/A",
                            "IsExactMatch": True,
                            "IsRealAddress": True,
                            "Descriptor": "ND_10A",
                        }
                    ],
                )
            return httpx.Response(200, json=[])

        respx.get(f"{ARUBA_API_BASE}/GetHouseNumbers").mock(side_effect=_house_side_effect)
        respx.post(f"{ARUBA_API_BASE}/GetAddressNumberAvailability").mock(
            return_value=httpx.Response(
                200,
                json={"IsAvailable": False, "TechnologyCode": None, "IsOnPianetaFibra": False},
            )
        )

        client = ArubaClient()
        res = await client.check_address(MILANO, "Via Torino", "10a")
        assert res.status == "ok"
        assert res.egon_id == "EGON_10A"
        assert queried_terms == ["10a", "10/A"]

        # Unmatched color civico tries [raw, canonical '10 R', base '10'] capped at 3 attempts
        queried_terms.clear()
        res_missing = await client.check_address(MILANO, "Via Torino", "10 rosso")
        assert res_missing.status == "not_found"
        assert queried_terms == ["10 rosso", "10 R", "10"]

    @respx.mock
    async def test_r3d7_fwa_catalog_branch(self) -> None:
        """R3D-7: FWA commercial technology branch maps to unavailable FTTH / best_tech='FWA'."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "16246", "CityName": "ZOGNO", "CityNameDisplay": "ZOGNO (BG)"}],
            addresses=[
                {"AddressCode": "ADDR_FWA", "AddressName": "VIA MONTE", "Descriptor": "SD_FWA"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_FWA",
                    "HouseNumberName": "5",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_FWA",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FWA",
                "AddressData": "ENC_FWA",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "ProviderCode": "OF",
                            "TechnologyCode": "FWA",
                            "TechnologyVariantCode": "OF_FWA_100",
                            "SpeedSpecification": {
                                "MaxStandardDownload": 100,
                                "MaxStandardUpload": 50,
                                "EstimatedDownload": 85.5,
                                "EstimatedUpload": 40.0,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Monte", "5")
        assert result.status == "ok"
        assert result.ftth_status == "unavailable"
        assert result.best_technology == "FWA"
        assert result.wholesalers == []
        assert result.max_download_mbps == 100.0
        assert result.max_upload_mbps == 50.0
        assert result.estimated_download_mbps == pytest.approx(85.5)
        assert result.estimated_upload_mbps == pytest.approx(40.0)
        assert result.egon_id == "EGON_FWA"

    @respx.mock
    async def test_r3d7_unrecognized_tech_catalog_branch(self) -> None:
        """R3D-7: unrecognized technology code returns status='ok', UNKNOWN with caveat."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "16246", "CityName": "ZOGNO", "CityNameDisplay": "ZOGNO (BG)"}],
            addresses=[
                {"AddressCode": "ADDR_UNK", "AddressName": "VIA MONTE", "Descriptor": "SD_UNK"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_UNK",
                    "HouseNumberName": "7",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_UNK",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "SAT_LEO",
                "AddressData": "ENC_UNK",
                "IsOnPianetaFibra": False,
            },
            catalog={"PlanConfigurations": []},
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Monte", "7")
        assert result.status == "ok"
        assert result.ftth_status == "unknown"
        assert result.best_technology == "UNKNOWN"
        assert result.wholesalers == []
        assert any("SAT_LEO" in c for c in result.caveats)

    def test_r3d7_to_positive_float_kbps_units(self) -> None:
        """R3D-7: _to_positive_float converts kbps / kbit/s to Mbps accurately."""
        from fibra_italia_mcp.sources.aruba import _to_positive_float

        assert _to_positive_float({"Value": "500000", "Unit": "kbps"}) == 500.0
        assert _to_positive_float({"Value": "2500", "Unit": "kbit/s"}) == 2.5
        assert _to_positive_float({"Value": "0", "Unit": "kbps"}) is None


class TestArubaRound4Regressions:
    @respx.mock
    async def test_r4b11_best_plan_ranks_estimated_speeds_when_max_standard_missing(self) -> None:
        """R4B-11: plans with EstimatedDownload/Upload outrank speedless plans when max is None."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "16246", "CityName": "ZOGNO", "CityNameDisplay": "ZOGNO (BG)"}],
            addresses=[
                {"AddressCode": "ADDR_ROMA", "AddressName": "VIA ROMA", "Descriptor": "SD_ROMA"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_1",
                    "HouseNumberName": "1",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_1",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTC",
                "AddressData": "ENC_FTTC_MULTI",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTC",
                            "TechnologyVariantCode": "FW_VULA_NO_EST",
                            "SpeedSpecification": {
                                "MaxStandardDownload": None,
                                "MaxStandardUpload": None,
                                "EstimatedDownload": None,
                                "EstimatedUpload": None,
                            },
                        },
                        "AvailableAddons": [],
                    },
                    {
                        "FiberService": {
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTC",
                            "TechnologyVariantCode": "FW_VULA_WITH_EST_LOW_UP",
                            "SpeedSpecification": {
                                "MaxStandardDownload": None,
                                "MaxStandardUpload": None,
                                "EstimatedDownload": 134.11,
                                "EstimatedUpload": 10.0,
                            },
                        },
                        "AvailableAddons": [],
                    },
                    {
                        "FiberService": {
                            "ProviderCode": "FW",
                            "TechnologyCode": "FTTC",
                            "TechnologyVariantCode": "FW_VULA_WITH_EST_HIGH_UP",
                            "SpeedSpecification": {
                                "MaxStandardDownload": None,
                                "MaxStandardUpload": None,
                                "EstimatedDownload": 134.11,
                                "EstimatedUpload": 20.0,
                            },
                        },
                        "AvailableAddons": [],
                    },
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Roma", "1")
        assert result.status == "ok"
        assert result.ftth_status == "unavailable"
        assert result.best_technology == "FTTC"
        assert result.estimated_download_mbps == pytest.approx(134.11)
        assert result.estimated_upload_mbps == pytest.approx(20.0)
        assert result.details["technology_variant_code"] == "FW_VULA_WITH_EST_HIGH_UP"

    @respx.mock
    @pytest.mark.parametrize("address_data", [None, "", "   "])
    async def test_r4b11_missing_address_data_appends_missing_catalog_caveat(
        self,
        address_data: str | None,
    ) -> None:
        """R4B-11: IsAvailable=True without AddressData appends an explanatory caveat."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_2",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "FTTH",
                "AddressData": address_data,
                "IsOnPianetaFibra": False,
            },
            catalog=None,
        )
        catalog_route = respx.post(f"{ARUBA_API_BASE}/GetCatalog").mock(
            return_value=httpx.Response(500)
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert not catalog_route.called
        assert (
            "Aruba confirmed availability but returned no catalog details "
            "(missing AddressData or PlanConfigurations)."
        ) in result.caveats

    @respx.mock
    @pytest.mark.parametrize("tech_code", ["FTTH", "FTTC", "FWA"])
    @pytest.mark.parametrize("catalog_payload", [{"PlanConfigurations": []}, {}])
    async def test_r4b11_empty_plan_configurations_appends_missing_catalog_caveat(
        self,
        tech_code: str,
        catalog_payload: dict[str, Any],
    ) -> None:
        """R4B-11: empty or missing PlanConfigurations appends an explanatory caveat."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "16246", "CityName": "ZOGNO", "CityNameDisplay": "ZOGNO (BG)"}],
            addresses=[{"AddressCode": "ADDR_1", "AddressName": "VIA ROMA", "Descriptor": "SD_1"}],
            house_numbers=[
                {
                    "HouseNumberCode": "EGON_1",
                    "HouseNumberName": "1",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_1",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": tech_code,
                "AddressData": "ENC_VALID",
                "IsOnPianetaFibra": False,
            },
            catalog=catalog_payload,
        )

        client = ArubaClient()
        result = await client.check_address(ZOGNO, "Via Roma", "1")
        assert result.status == "ok"
        assert result.best_technology == tech_code
        assert (
            "Aruba confirmed availability but returned no catalog details "
            "(missing AddressData or PlanConfigurations)."
        ) in result.caveats


class TestArubaRound5Regressions:
    @respx.mock
    @pytest.mark.parametrize("bad_fs_tech", ["   ", "\t\n", "", False, 123, ["FTTH"]])
    async def test_r5b11_whitespace_or_non_str_fiber_service_tech_falls_back_to_availability(
        self,
        bad_fs_tech: Any,
    ) -> None:
        """R5B-11: whitespace/non-str FiberService.TechnologyCode falls back to availability."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": "380100004404475",
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": True,
                "TechnologyCode": "  ftth  ",
                "AddressData": "ENC_VALID",
                "IsOnPianetaFibra": False,
            },
            catalog={
                "PlanConfigurations": [
                    {
                        "FiberService": {
                            "ProviderCode": "OF",
                            "TechnologyCode": bad_fs_tech,
                            "SpeedSpecification": {
                                "MaxStandardDownload": 2500,
                                "MaxStandardUpload": 1000,
                            },
                        },
                        "AvailableAddons": [],
                    }
                ]
            },
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "ok"
        assert result.ftth_status == "available"
        assert result.best_technology == "FTTH"
        assert result.wholesalers == ["Open Fiber"]

    def test_r5b11_select_address_and_house_reject_whitespace_code_and_descriptor(self) -> None:
        """R5B-11: whitespace-only or non-scalar AddressCode/Descriptor candidates are skipped."""
        from fibra_italia_mcp.sources.aruba import _select_address, _select_house_number

        valid_addr = {
            "AddressCode": "ADDR_OK",
            "AddressName": "VIA TORINO",
            "Descriptor": "SD_OK",
        }
        selected_addr = _select_address(
            [
                {
                    "AddressCode": "   ",
                    "AddressName": "VIA TORINO",
                    "Descriptor": "SD_BLANK_CODE",
                },
                {
                    "AddressCode": "ADDR_BLANK_DESC",
                    "AddressName": "VIA TORINO",
                    "Descriptor": "   ",
                },
                {
                    "AddressCode": False,
                    "AddressName": "VIA TORINO",
                    "Descriptor": "SD_BOOL_CODE",
                },
                {
                    "AddressCode": "ADDR_BOOL_DESC",
                    "AddressName": "VIA TORINO",
                    "Descriptor": True,
                },
                valid_addr,
            ],
            "Via Torino",
        )
        assert selected_addr == valid_addr

        valid_house = {
            "HouseNumberCode": "EGON_2",
            "HouseNumberName": "2",
            "IsRealAddress": True,
            "IsExactMatch": True,
            "Descriptor": "ND_OK",
        }
        selected_house = _select_house_number(
            [
                {
                    "HouseNumberCode": "EGON_BLANK",
                    "HouseNumberName": "2",
                    "IsRealAddress": True,
                    "IsExactMatch": True,
                    "Descriptor": "   ",
                },
                {
                    "HouseNumberCode": "EGON_BOOL",
                    "HouseNumberName": "2",
                    "IsRealAddress": True,
                    "IsExactMatch": True,
                    "Descriptor": True,
                },
                valid_house,
            ],
            CivicKey(base_number="2"),
        )
        assert selected_house == valid_house

    @respx.mock
    @pytest.mark.parametrize(
        ("raw_code", "expected_egon"),
        [
            (False, None),
            (True, None),
            ("   ", None),
            ("", None),
            (["380100004404475"], None),
            ({"id": "380100004404475"}, None),
            (123.45, None),
            (380100004404475, "380100004404475"),
            (" 380100004404475 ", "380100004404475"),
        ],
    )
    async def test_r5b11_egon_id_restricts_to_non_bool_str_or_int(
        self,
        raw_code: Any,
        expected_egon: str | None,
    ) -> None:
        """R5B-11: egon_id accepts only non-bool (str, int) and never stringifies False/True."""
        _mock_5step_aruba(
            respx,
            cities=[{"CityCode": "15146", "CityName": "MILANO", "CityNameDisplay": "MILANO (MI)"}],
            addresses=[
                {"AddressCode": "ADDR_1", "AddressName": "VIA TORINO", "Descriptor": "SD_1"}
            ],
            house_numbers=[
                {
                    "HouseNumberCode": raw_code,
                    "HouseNumberName": "2",
                    "IsExactMatch": True,
                    "IsRealAddress": True,
                    "Descriptor": "ND_2",
                }
            ],
            availability={
                "IsAvailable": False,
                "TechnologyCode": None,
                "IsOnPianetaFibra": False,
            },
            catalog=None,
        )

        client = ArubaClient()
        result = await client.check_address(MILANO, "Via Torino", "2")
        assert result.status == "ok"
        assert result.egon_id == expected_egon

    def test_r5c2_r5c3_exports_and_parsed_plan_cleanliness(self) -> None:
        """R5C-2 & R5C-3: export ArubaCacheKey/ClientFactory and drop unused _ParsedPlan.plan."""
        import dataclasses

        import fibra_italia_mcp.sources.aruba as aruba_mod

        assert "ArubaCacheKey" in aruba_mod.__all__
        assert "ClientFactory" in aruba_mod.__all__
        assert "plan" not in {f.name for f in dataclasses.fields(aruba_mod._ParsedPlan)}
