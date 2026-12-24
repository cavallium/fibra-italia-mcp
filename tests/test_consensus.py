"""Exhaustive unit tests for the 16-row vendor-agnostic consensus decision table."""

from __future__ import annotations

import ast
import inspect
from itertools import product

import pytest

from fibra_italia_mcp import consensus
from fibra_italia_mcp.consensus import compute_consensus
from fibra_italia_mcp.models import CivicSourceResult, Coordinates, FtthStatus, Technology

_UNSET: object = object()


def _make_live(
    ftth_status: FtthStatus,
    *,
    best_technology: Technology | None = None,
    wholesalers: list[str] | None = None,
    max_download_mbps: float | object | None = _UNSET,
    max_upload_mbps: float | object | None = _UNSET,
    estimated_download_mbps: float | None = None,
    estimated_upload_mbps: float | None = None,
    egon_id: str | None = "380100004404475",
    status: str | None = None,
) -> CivicSourceResult:
    if ftth_status == "available":
        tech: Technology = best_technology or "FTTH"
        return CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="ok",
            ftth_status="available",
            best_technology=tech,
            wholesalers=["Open Fiber"] if wholesalers is None else wholesalers,
            max_download_mbps=(
                2500.0 if max_download_mbps is _UNSET else max_download_mbps  # type: ignore[arg-type]
            ),
            max_upload_mbps=(
                1000.0 if max_upload_mbps is _UNSET else max_upload_mbps  # type: ignore[arg-type]
            ),
            egon_id=egon_id,
        )
    if ftth_status == "unavailable":
        tech = best_technology or "FTTC"
        return CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="ok",
            ftth_status="unavailable",
            best_technology=tech,
            wholesalers=[],
            max_download_mbps=(
                (200.0 if tech == "FTTC" else None)
                if max_download_mbps is _UNSET
                else max_download_mbps  # type: ignore[arg-type]
            ),
            max_upload_mbps=(
                (20.0 if tech == "FTTC" else None) if max_upload_mbps is _UNSET else max_upload_mbps  # type: ignore[arg-type]
            ),
            estimated_download_mbps=estimated_download_mbps,
            estimated_upload_mbps=estimated_upload_mbps,
            egon_id=egon_id,
        )
    return CivicSourceResult(
        source="aruba_live",
        source_kind="live_commercial",
        status=status or "skipped",  # type: ignore[arg-type]
        ftth_status="unknown",
        best_technology=best_technology or "UNKNOWN",
        egon_id=egon_id if status == "ok" else None,
    )


def _make_grid(
    ftth_status: FtthStatus,
    *,
    best_technology: Technology | None = None,
    wholesalers: list[str] | None = None,
    max_download_mbps: float | object | None = _UNSET,
    max_upload_mbps: float | object | None = _UNSET,
    secondary_non_ftth_tech: str | None = None,
    status: str | None = None,
) -> CivicSourceResult:
    details = {}
    if secondary_non_ftth_tech is not None:
        details["secondary_non_ftth_tech"] = secondary_non_ftth_tech

    if ftth_status == "available":
        return CivicSourceResult(
            source="agcom_visura_20m",
            source_kind="institutional_grid_20m",
            status="ok",
            ftth_status="available",
            best_technology=best_technology or "FTTH",
            wholesalers=["FiberCop", "Open Fiber"] if wholesalers is None else wholesalers,
            max_download_mbps=(
                1000.0 if max_download_mbps is _UNSET else max_download_mbps  # type: ignore[arg-type]
            ),
            max_upload_mbps=(
                None if max_upload_mbps is _UNSET else max_upload_mbps  # type: ignore[arg-type]
            ),
            grid_20m_id="GRID_20M_1",
            coordinates=Coordinates(lat=45.4642, lon=9.1900),
            details=details,
        )
    if ftth_status == "unavailable":
        tech: Technology = best_technology or "FTTC"
        return CivicSourceResult(
            source="agcom_visura_20m",
            source_kind="institutional_grid_20m",
            status="ok",
            ftth_status="unavailable",
            best_technology=tech,
            wholesalers=[],
            max_download_mbps=(
                (150.0 if tech == "FTTC" else 30.0 if tech == "FWA" else None)
                if max_download_mbps is _UNSET
                else max_download_mbps  # type: ignore[arg-type]
            ),
            max_upload_mbps=(
                None if max_upload_mbps is _UNSET else max_upload_mbps  # type: ignore[arg-type]
            ),
            grid_20m_id="GRID_20M_1",
            coordinates=Coordinates(lat=45.4642, lon=9.1900),
            details=details,
        )
    return CivicSourceResult(
        source="agcom_visura_20m",
        source_kind="institutional_grid_20m",
        status=status or "error",  # type: ignore[arg-type]
        ftth_status="unknown",
        best_technology="UNKNOWN",
    )


def _make_pnrr(
    ftth_status: FtthStatus,
    *,
    wholesalers: list[str] | None = None,
    planned_operator: str | None = "Open Fiber",
    max_download_mbps: float | None = None,
    max_upload_mbps: float | None = None,
) -> CivicSourceResult:
    if ftth_status == "available":
        return CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="ok",
            ftth_status="available",
            best_technology="FTTH",
            wholesalers=["Open Fiber"] if wholesalers is None else wholesalers,
            max_download_mbps=1000.0 if max_download_mbps is None else max_download_mbps,
            max_upload_mbps=max_upload_mbps,
        )
    if ftth_status == "planned":
        return CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="ok",
            ftth_status="planned",
            best_technology="UNKNOWN",
            wholesalers=[],
            planned_operator=planned_operator,
        )
    if ftth_status == "unavailable":
        return CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="ok",
            ftth_status="unavailable",
            best_technology="UNKNOWN",
            wholesalers=[],
        )
    return CivicSourceResult(
        source="connetti_pnrr_1g",
        source_kind="pnrr_plan",
        status="not_found",
        ftth_status="unknown",
        best_technology="UNKNOWN",
    )


# Expected outcome lookup for all 36 (live, grid, pnrr) combinations across the 16 rows
def _expected_row_spec(
    live_s: FtthStatus, grid_s: FtthStatus, pnrr_s: FtthStatus
) -> tuple[int, bool | None, str, str, list[str], bool]:
    """Return (row, sellable, ftth_available, confidence, wholesalers, expect_caveat)."""
    # Row 1
    if live_s == "available" and grid_s == "available":
        extra = {"Open Fiber"} if pnrr_s == "available" else set()
        w = sorted({"Open Fiber", "FiberCop"} | extra)
        return (1, True, "yes", "high", w, False)
    # Row 2
    if live_s == "available" and grid_s != "available" and pnrr_s == "available":
        return (2, True, "yes", "high", ["Open Fiber"], grid_s == "unavailable")
    # Row 3
    if live_s == "available" and grid_s != "available" and pnrr_s != "available":
        # grid_s is unavailable or unknown (with status="error" in helper)
        return (3, True, "yes", "medium", ["Open Fiber"], True)
    # Row 4
    if live_s == "unavailable" and pnrr_s == "available":
        return (4, False, "yes", "low", ["Open Fiber"], True)
    # Row 5
    if live_s == "unavailable" and grid_s == "available" and pnrr_s == "planned":
        return (5, False, "planned", "medium", [], True)
    # Row 6
    if live_s == "unavailable" and grid_s == "available" and pnrr_s in {"unavailable", "unknown"}:
        return (6, False, "no", "medium", [], True)
    # Row 7
    if live_s == "unavailable" and grid_s in {"unavailable", "unknown"} and pnrr_s == "planned":
        return (7, False, "planned", "high", [], True)
    # Row 8
    if live_s == "unavailable" and grid_s == "unavailable" and pnrr_s in {"unavailable", "unknown"}:
        return (8, False, "no", "high", [], False)
    # Row 9
    if live_s == "unavailable" and grid_s == "unknown" and pnrr_s in {"unavailable", "unknown"}:
        return (9, False, "no", "medium", [], True)
    # Row 10
    if live_s == "unknown" and grid_s == "available" and pnrr_s == "available":
        return (10, None, "yes", "medium", ["FiberCop", "Open Fiber"], True)
    # Row 11
    if live_s == "unknown" and grid_s == "available" and pnrr_s != "available":
        return (11, None, "yes", "medium", ["FiberCop", "Open Fiber"], True)
    # Row 12
    if live_s == "unknown" and grid_s != "available" and pnrr_s == "available":
        return (12, None, "yes", "medium", ["Open Fiber"], True)
    # Row 13
    if live_s == "unknown" and grid_s != "available" and pnrr_s == "planned":
        return (13, None, "planned", "medium", [], True)
    # Row 14
    if live_s == "unknown" and grid_s == "unavailable" and pnrr_s in {"unavailable", "unknown"}:
        return (14, None, "no", "medium", [], True)
    # Row 15
    if live_s == "unknown" and grid_s == "unknown" and pnrr_s == "unavailable":
        return (15, None, "unknown", "low", [], True)
    # Row 16
    if live_s == "unknown" and grid_s == "unknown" and pnrr_s == "unknown":
        return (16, None, "unknown", "low", [], True)
    raise AssertionError(f"Unhandled tuple: {(live_s, grid_s, pnrr_s)}")


ALL_36_COMBINATIONS: list[tuple[FtthStatus, FtthStatus, FtthStatus]] = list(
    product(
        ("available", "unavailable", "unknown"),
        ("available", "unavailable", "unknown"),
        ("available", "planned", "unavailable", "unknown"),
    )
)


class TestConsensusDecisionTable:
    def test_all_16_rows_covered_by_36_combinations(self) -> None:
        assert len(ALL_36_COMBINATIONS) == 36
        rows_hit = {_expected_row_spec(l_s, g_s, p_s)[0] for l_s, g_s, p_s in ALL_36_COMBINATIONS}
        assert rows_hit == set(range(1, 17))

    @pytest.mark.parametrize(("live_s", "grid_s", "pnrr_s"), ALL_36_COMBINATIONS)
    def test_exhaustive_36_combinations(
        self,
        live_s: FtthStatus,
        grid_s: FtthStatus,
        pnrr_s: FtthStatus,
    ) -> None:
        live = _make_live(live_s)
        grid = _make_grid(grid_s)
        pnrr = _make_pnrr(pnrr_s)

        row_num, exp_sellable, exp_avail, exp_conf, exp_wholesalers, exp_caveat = (
            _expected_row_spec(live_s, grid_s, pnrr_s)
        )

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.real_sellable_ftth is exp_sellable, f"Row {row_num}"
        assert verdict.ftth_available == exp_avail, f"Row {row_num}"
        assert verdict.confidence == exp_conf, f"Row {row_num}"
        assert verdict.wholesalers == exp_wholesalers, f"Row {row_num}"
        if exp_avail == "yes":
            assert verdict.best_technology == "FTTH", f"Row {row_num}"
        else:
            assert verdict.best_technology != "FTTH", f"Row {row_num} leaked FTTH!"
        if exp_avail == "planned" or (row_num == 11 and pnrr_s == "planned"):
            assert verdict.planned_operator == "Open Fiber", f"Row {row_num}"
        else:
            assert verdict.planned_operator is None, f"Row {row_num}"
        if exp_caveat:
            assert len(verdict.caveats) >= 1, f"Row {row_num} missing caveat"
        else:
            assert verdict.caveats == [], f"Row {row_num} unexpected caveat: {verdict.caveats}"


class TestConsensusInvariants:
    def test_row4_excludes_grid_neighbor_wholesalers_and_uses_pnrr_only(self) -> None:
        live = _make_live("unavailable", best_technology="FTTC")
        grid = _make_grid("available", wholesalers=["FiberCop", "Open Fiber"])
        pnrr = _make_pnrr("available", wholesalers=["Open Fiber"], max_download_mbps=1000.0)

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.real_sellable_ftth is False
        assert verdict.ftth_available == "yes"
        assert verdict.confidence == "low"
        assert verdict.best_technology == "FTTH"
        assert verdict.wholesalers == ["Open Fiber"]  # FiberCop from grid excluded!
        assert verdict.max_download_mbps == 1000.0
        assert verdict.max_upload_mbps is None

    @pytest.mark.parametrize("pnrr_s", ["planned", "unavailable", "unknown"])
    def test_rows_5_and_6_never_leak_grid_ftth_into_best_technology_or_speeds(
        self, pnrr_s: FtthStatus
    ) -> None:
        # Live says NONE (no FTTC/FWA), grid says FTTH (1000 Mbps) + secondary FWA
        live = _make_live("unavailable", best_technology="NONE")
        grid = _make_grid(
            "available",
            best_technology="FTTH",
            wholesalers=["FiberCop", "Open Fiber"],
            max_download_mbps=1000.0,
            max_upload_mbps=300.0,
            secondary_non_ftth_tech="FWA",
        )
        pnrr = _make_pnrr(pnrr_s)

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.real_sellable_ftth is False
        assert verdict.wholesalers == []
        assert verdict.best_technology == "FWA"
        # Grid's primary profile is FTTH, NOT FWA -> must NOT copy grid FTTH speed!
        assert verdict.max_download_mbps is None
        assert verdict.max_upload_mbps is None

    @pytest.mark.parametrize("pnrr_s", ["planned", "unavailable", "unknown"])
    def test_rows_5_and_6_with_live_none_and_no_secondary_grid_tech_returns_none(
        self, pnrr_s: FtthStatus
    ) -> None:
        live = _make_live("unavailable", best_technology="NONE")
        grid = _make_grid(
            "available",
            best_technology="FTTH",
            wholesalers=["FiberCop"],
            max_download_mbps=1000.0,
        )
        pnrr = _make_pnrr(pnrr_s)

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.best_technology == "NONE"
        assert verdict.max_download_mbps is None
        assert verdict.max_upload_mbps is None
        assert verdict.wholesalers == []

    def test_rows_5_and_6_live_fttc_keeps_live_fttc_speed_and_estimated(self) -> None:
        live = _make_live(
            "unavailable",
            best_technology="FTTC",
            max_download_mbps=200.0,
            max_upload_mbps=20.0,
            estimated_download_mbps=134.11,
            estimated_upload_mbps=20.0,
        )
        grid = _make_grid(
            "available",
            best_technology="FTTH",
            wholesalers=["FiberCop"],
            max_download_mbps=1000.0,
        )
        pnrr = _make_pnrr("unknown")

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.ftth_available == "no"
        assert verdict.best_technology == "FTTC"
        assert verdict.wholesalers == []
        assert verdict.max_download_mbps == 200.0
        assert verdict.max_upload_mbps == 20.0
        assert verdict.estimated_download_mbps == pytest.approx(134.11)
        assert verdict.estimated_upload_mbps == pytest.approx(20.0)

    def test_single_profile_speed_binding_never_mixes_download_and_upload_across_sources(
        self,
    ) -> None:
        # Live has FTTH download=2500, upload=None; pnrr has download=1000, upload=500.
        # Verdict must bind BOTH download and upload to live (2500, None), never (2500, 500)!
        live = _make_live("available", max_download_mbps=2500.0, max_upload_mbps=None)
        grid = _make_grid("available", max_download_mbps=1000.0, max_upload_mbps=300.0)
        pnrr = _make_pnrr("available", max_download_mbps=1000.0, max_upload_mbps=500.0)

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.max_download_mbps == 2500.0
        assert verdict.max_upload_mbps is None

    def test_ftth_speed_precedence_live_then_pnrr_then_grid(self) -> None:
        # Live skipped -> pnrr wins over grid
        live = _make_live("unknown")
        grid = _make_grid("available", max_download_mbps=1000.0, max_upload_mbps=None)
        pnrr = _make_pnrr("available", max_download_mbps=1000.0, max_upload_mbps=300.0)

        verdict = compute_consensus(live, grid, pnrr)
        assert verdict.max_download_mbps == 1000.0
        assert verdict.max_upload_mbps == 300.0

        # Both live and pnrr absent -> grid wins
        verdict_grid_only = compute_consensus(live, grid, _make_pnrr("unknown"))
        assert verdict_grid_only.max_download_mbps == 1000.0
        assert verdict_grid_only.max_upload_mbps is None

    def test_canonical_deduplicated_sorted_wholesalers(self) -> None:
        live = _make_live("available", wholesalers=["Open Fiber"])
        grid = _make_grid("available", wholesalers=["Open Fiber", "FiberCop", "  FiberCop "])
        pnrr = _make_pnrr("available", wholesalers=["Open Fiber"])

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.wholesalers == ["FiberCop", "Open Fiber"]

    def test_propagates_egon_grid_id_and_coordinates(self) -> None:
        live = _make_live("available", egon_id="380100004404475")
        grid = _make_grid("available")
        pnrr = _make_pnrr("unknown")

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.egon_id == "380100004404475"
        assert verdict.agcom_grid_20m_id == "GRID_20M_1"
        assert verdict.coordinates == Coordinates(lat=45.4642, lon=9.1900)

    def test_row14_grid_only_fttc_binds_grid_speed_profile(self) -> None:
        live = _make_live("unknown")
        grid = _make_grid("unavailable", best_technology="FTTC", max_download_mbps=150.0)
        pnrr = _make_pnrr("unknown")

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.real_sellable_ftth is None
        assert verdict.ftth_available == "no"
        assert verdict.confidence == "medium"
        assert verdict.best_technology == "FTTC"
        assert verdict.max_download_mbps == 150.0
        assert verdict.max_upload_mbps is None

    @pytest.mark.parametrize("grid_status", ["not_found", "error", "skipped"])
    def test_row3_emits_caveat_for_any_unknown_grid_status(self, grid_status: str) -> None:
        live = _make_live("available")
        grid = _make_grid("unknown", status=grid_status)
        pnrr = _make_pnrr("unknown")

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.ftth_available == "yes"
        assert verdict.real_sellable_ftth is True
        assert verdict.confidence == "medium"
        assert len(verdict.caveats) >= 1

    def test_row11_pnrr_planned_sets_planned_operator_and_caveat(self) -> None:
        live = _make_live("unknown")
        grid = _make_grid("available", wholesalers=["FiberCop"])
        pnrr = _make_pnrr("planned", planned_operator="Open Fiber")

        verdict = compute_consensus(live, grid, pnrr)

        assert verdict.ftth_available == "yes"
        assert verdict.real_sellable_ftth is None
        assert verdict.confidence == "medium"
        assert verdict.wholesalers == ["FiberCop"]
        assert verdict.planned_operator == "Open Fiber"
        assert len(verdict.caveats) >= 2
        assert any("planned" in c.lower() and "adjacent" in c.lower() for c in verdict.caveats)

    def test_row16_distinguishes_all_errored_from_genuine_not_found(self) -> None:
        err_live = CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="error",
            ftth_status="unknown",
            best_technology="UNKNOWN",
            error="timeout",
        )
        err_grid = _make_grid("unknown", status="error")
        err_pnrr = CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="error",
            ftth_status="unknown",
            best_technology="UNKNOWN",
            error="503",
        )

        v_all_err = compute_consensus(err_live, err_grid, err_pnrr)
        assert v_all_err.caveats == ["All queried coverage sources failed or timed out."]

        # Live skipped, remaining two errored -> still all queried errored!
        skip_live = _make_live("unknown")
        v_queried_err = compute_consensus(skip_live, err_grid, err_pnrr)
        assert v_queried_err.caveats == ["All queried coverage sources failed or timed out."]

        # Genuine not_found
        nf_grid = _make_grid("unknown", status="not_found")
        nf_pnrr = _make_pnrr("unknown")
        v_not_found = compute_consensus(skip_live, nf_grid, nf_pnrr)
        assert v_not_found.caveats == ["No source matched the address."]

        # R3A-8: Source matched address (status="ok", egon_id populated) with inconclusive FTTH
        ok_inconclusive_live = _make_live(
            "unknown",
            status="ok",
            egon_id="380100004404475",
        )
        v_inconclusive = compute_consensus(ok_inconclusive_live, nf_grid, nf_pnrr)
        assert v_inconclusive.ftth_available == "unknown"
        assert v_inconclusive.egon_id == "380100004404475"
        assert v_inconclusive.caveats == [
            "One or more sources matched the address but returned inconclusive FTTH availability."
        ]

    def test_r5a8_unexpected_live_planned_handled_explicitly(self) -> None:
        """R5A-8: unexpected live ftth_status=='planned' must not say live check not available."""
        live_planned = CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="ok",
            ftth_status="planned",
            best_technology="FTTC",
            planned_operator="Open Fiber",
            max_download_mbps=200.0,
            max_upload_mbps=20.0,
        )
        verdict = compute_consensus(live_planned, _make_grid("unknown"), _make_pnrr("unknown"))
        assert verdict.real_sellable_ftth is False
        assert verdict.ftth_available == "planned"
        assert verdict.planned_operator == "Open Fiber"
        assert verdict.best_technology == "FTTC"
        assert verdict.wholesalers == []
        assert all("not available" not in c.lower() for c in verdict.caveats)
        assert any("planned" in c.lower() for c in verdict.caveats)

    def test_r5a8_row3_grid_ok_unknown_emits_inconclusive_caveat(self) -> None:
        """R5A-8: Row 3 with grid.status=='ok' & ftth_status=='unknown' notes inconclusive."""
        live = _make_live("available")
        grid = _make_grid("unknown", status="ok")
        pnrr = _make_pnrr("unknown")

        verdict = compute_consensus(live, grid, pnrr)
        assert verdict.ftth_available == "yes"
        assert verdict.confidence == "medium"
        assert any("inconclusive" in c.lower() for c in verdict.caveats)
        assert all("was unavailable" not in c.lower() for c in verdict.caveats)

    def test_r5a8_row12_grid_unavailable_emits_discrepancy_caveat(self) -> None:
        """R5A-8: Row 12 with grid_s=='unavailable' adds discrepancy caveat vs PNRR available."""
        live = _make_live("unknown")
        grid = _make_grid("unavailable", best_technology="FTTC")
        pnrr = _make_pnrr("available", wholesalers=["Open Fiber"])

        verdict = compute_consensus(live, grid, pnrr)
        assert verdict.ftth_available == "yes"
        assert verdict.real_sellable_ftth is None
        assert any("discrepancy" in c.lower() and "non-ftth" in c.lower() for c in verdict.caveats)

    def test_r5a10_canonicalizes_wholesaler_aliases_and_filters_placeholders(self) -> None:
        """R5A-10: _canonical_wholesalers canonicalizes vendor aliases and drops placeholders."""
        live = _make_live("available", wholesalers=["OpenFiber", "-", "N/A"])
        grid = _make_grid(
            "available",
            wholesalers=["Open Fiber S.p.A.", "FIBERCOP", "Fastweb S.p.A.", "  "],
        )
        pnrr = _make_pnrr("available", wholesalers=["FiberCop S.p.A."])

        verdict = compute_consensus(live, grid, pnrr)
        assert verdict.wholesalers == ["Fastweb", "FiberCop", "Open Fiber"]


class TestConsensusZeroVendorLiterals:
    def test_no_vendor_specific_string_literals_in_consensus_ast(self) -> None:
        """consensus.py must contain ZERO vendor-specific string literals."""
        source = inspect.getsource(consensus)
        tree = ast.parse(source)

        forbidden_exact = {
            "OF",
            "FW",
            "Vendibile",
            "Connesso",
            "Annullato",
            "In esecuzione",
            "In progettazione",
            "Da bando",
            "infrastruttura_ftthb_all",
            "ftth_best",
            "fttc_best",
            "OF_FTTH_XGSPON",
            "OF_FTTH_AB_XGSPON",
            "OF_FTTH_I1G",
            "FW_FTTH",
            "FW_VULA_EVDSL",
            "aruba_live",
            "agcom_visura_20m",
            "connetti_pnrr_1g",
        }
        forbidden_substrings = (
            "infrastruttura_ftth",
            "vendibile",
            "connesso",
            "aruba",
            "agcom",
            "connetti",
            "fibercop",
            "open fiber",
            "fastweb",
            "xgspon",
            "vula",
        )

        string_literals = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]

        for lit in string_literals:
            assert lit not in forbidden_exact, f"Forbidden vendor literal in consensus.py: {lit!r}"
            low = lit.lower()
            for sub in forbidden_substrings:
                assert sub not in low, (
                    f"Forbidden vendor substring {sub!r} found in consensus.py literal {lit!r}"
                )
