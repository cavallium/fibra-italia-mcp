"""Shared pytest fixtures, canonical municipality refs, and live-test guard."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from pathlib import Path

import pytest

from fibra_italia_mcp.models import MunicipalityRef


def pytest_collection_modifyitems(
    config: pytest.Config,  # noqa: ARG001
    items: list[pytest.Item],
) -> None:
    """Skip @pytest.mark.live tests unless RUN_LIVE_TESTS=1 is explicitly set."""
    if os.environ.get("RUN_LIVE_TESTS", "").strip() == "1":
        return
    skip_live = pytest.mark.skip(
        reason="Live integration test skipped (set RUN_LIVE_TESTS=1 to enable)."
    )
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


def make_municipality(
    *,
    codice_istat: str,
    comune: str,
    provincia: str,
    sigla_provincia: str,
    regione: str,
    codice_regione: str,
    codice_catastale: str,
) -> MunicipalityRef:
    """Build a canonical MunicipalityRef for tests."""
    return MunicipalityRef(
        codice_istat=codice_istat,
        comune=comune,
        provincia=provincia,
        sigla_provincia=sigla_provincia,
        regione=regione,
        codice_regione=codice_regione,
        codice_catastale=codice_catastale,
    )


def age_file(path: Path, seconds: float) -> None:
    """Backdate a file's atime/mtime by the given number of seconds."""
    old = time.time() - seconds
    os.utime(path, (old, old))


MILANO_REF: MunicipalityRef = make_municipality(
    codice_istat="015146",
    comune="Milano",
    provincia="Milano",
    sigla_provincia="MI",
    regione="Lombardia",
    codice_regione="03",
    codice_catastale="F205",
)

ROMA_REF: MunicipalityRef = make_municipality(
    codice_istat="058091",
    comune="Roma",
    provincia="Roma",
    sigla_provincia="RM",
    regione="Lazio",
    codice_regione="12",
    codice_catastale="H501",
)

ZOGNO_REF: MunicipalityRef = make_municipality(
    codice_istat="016246",
    comune="Zogno",
    provincia="Bergamo",
    sigla_provincia="BG",
    regione="Lombardia",
    codice_regione="03",
    codice_catastale="M184",
)

OLBIA_REF: MunicipalityRef = make_municipality(
    codice_istat="113017",
    comune="Olbia",
    provincia="Gallura Nord-Est Sardegna",
    sigla_provincia="OT",
    regione="Sardegna",
    codice_regione="20",
    codice_catastale="G015",
)

FIRENZE_REF: MunicipalityRef = make_municipality(
    codice_istat="048017",
    comune="Firenze",
    provincia="Firenze",
    sigla_provincia="FI",
    regione="Toscana",
    codice_regione="09",
    codice_catastale="D612",
)

BOLZANO_REF: MunicipalityRef = make_municipality(
    codice_istat="021008",
    comune="Bolzano/Bozen",
    provincia="Bolzano/Bozen",
    sigla_provincia="BZ",
    regione="Trentino-Alto Adige/Südtirol",
    codice_regione="04",
    codice_catastale="A952",
)

AOSTA_REF: MunicipalityRef = make_municipality(
    codice_istat="007003",
    comune="Aosta",
    provincia="Valle d'Aosta/Vallée d'Aoste",
    sigla_provincia="AO",
    regione="Valle d'Aosta/Vallée d'Aoste",
    codice_regione="02",
    codice_catastale="A326",
)


@pytest.fixture
def milano_ref() -> MunicipalityRef:
    return MILANO_REF.model_copy(deep=True)


@pytest.fixture
def roma_ref() -> MunicipalityRef:
    return ROMA_REF.model_copy(deep=True)


@pytest.fixture
def zogno_ref() -> MunicipalityRef:
    return ZOGNO_REF.model_copy(deep=True)


@pytest.fixture
def olbia_ref() -> MunicipalityRef:
    return OLBIA_REF.model_copy(deep=True)


@pytest.fixture
def firenze_ref() -> MunicipalityRef:
    return FIRENZE_REF.model_copy(deep=True)


@pytest.fixture
def bolzano_ref() -> MunicipalityRef:
    return BOLZANO_REF.model_copy(deep=True)


@pytest.fixture
def aosta_ref() -> MunicipalityRef:
    return AOSTA_REF.model_copy(deep=True)


def extract_tool_payload(call_result: object) -> dict:
    """Extract JSON dict payload from MCP CallToolResult across mcp 1.x/2.x."""
    structured = getattr(call_result, "structured_content", None)
    if isinstance(structured, dict):
        return structured

    content: Iterable[object]
    if isinstance(call_result, tuple):
        content = call_result[0]
    else:
        content = getattr(call_result, "content", [])

    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            return json.loads(text)

    raise AssertionError(f"Unable to extract JSON payload from tool result: {call_result!r}")
