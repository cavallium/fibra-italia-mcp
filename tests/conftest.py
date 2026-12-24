"""Shared pytest fixtures and live-test guard for fibra-italia-mcp."""

from __future__ import annotations

import os
from collections.abc import Iterable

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


@pytest.fixture
def milano_ref() -> MunicipalityRef:
    return make_municipality(
        codice_istat="015146",
        comune="Milano",
        provincia="Milano",
        sigla_provincia="MI",
        regione="Lombardia",
        codice_regione="03",
        codice_catastale="F205",
    )


@pytest.fixture
def zogno_ref() -> MunicipalityRef:
    return make_municipality(
        codice_istat="016246",
        comune="Zogno",
        provincia="Bergamo",
        sigla_provincia="BG",
        regione="Lombardia",
        codice_regione="03",
        codice_catastale="M184",
    )


@pytest.fixture
def olbia_ref() -> MunicipalityRef:
    return make_municipality(
        codice_istat="113017",
        comune="Olbia",
        provincia="Gallura Nord-Est Sardegna",
        sigla_provincia="OT",
        regione="Sardegna",
        codice_regione="20",
        codice_catastale="G015",
    )


def extract_tool_payload(call_result: object) -> dict:
    """Extract JSON dict payload from MCP CallToolResult across mcp 1.x/2.x."""
    import json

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
