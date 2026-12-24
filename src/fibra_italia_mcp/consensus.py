"""Deterministic vendor-agnostic consensus synthesis for civic-address coverage."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, cast

from fibra_italia_mcp.models import (
    CivicSourceResult,
    ConfidenceLevel,
    ConsensusVerdict,
    FtthAvailable,
    Technology,
)

_NON_FTTH_ACTIVE_TECHS: frozenset[str] = frozenset({"FTTC", "FWA"})


def _canonical_wholesalers(*lists: Iterable[str]) -> list[str]:
    """Deduplicate (case-insensitively) and sort canonical active wholesaler names."""
    seen: dict[str, str] = {}
    for items in lists:
        for raw in items:
            cleaned = " ".join(raw.strip().split())
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key not in seen:
                seen[key] = cleaned
    return sorted(seen.values(), key=str.casefold)


def _format_operator_list(operators: list[str]) -> str:
    return ", ".join(operators) if operators else "unspecified operator"


def _resolve_non_ftth_technology(
    live: CivicSourceResult,
    grid: CivicSourceResult,
) -> Technology:
    """Resolve best non-FTTH technology, strictly excluding FTTH."""
    if live.best_technology in _NON_FTTH_ACTIVE_TECHS:
        return live.best_technology
    if grid.best_technology in _NON_FTTH_ACTIVE_TECHS:
        return grid.best_technology
    secondary = grid.details.get("secondary_non_ftth_tech")
    if isinstance(secondary, str) and secondary in _NON_FTTH_ACTIVE_TECHS:
        return cast(Literal["FTTC", "FWA"], secondary)
    if live.best_technology == "NONE" or grid.best_technology == "NONE":
        return "NONE"
    return "UNKNOWN"


def _bind_speed_profile(
    *,
    ftth_available: FtthAvailable,
    real_sellable_ftth: bool | None,
    best_technology: Technology,
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Bind download/upload and estimated speeds strictly to one matching source profile."""
    if ftth_available == "yes":
        candidates: list[CivicSourceResult] = [live, pnrr]
        if real_sellable_ftth is not False:
            candidates.append(grid)
        for src in candidates:
            if src.best_technology == "FTTH" and src.max_download_mbps is not None:
                return (
                    src.max_download_mbps,
                    src.max_upload_mbps,
                    src.estimated_download_mbps,
                    src.estimated_upload_mbps,
                )
        return None, None, None, None

    if best_technology in _NON_FTTH_ACTIVE_TECHS:
        for src in (live, grid):
            if src.best_technology == best_technology and (
                src.max_download_mbps is not None or src.estimated_download_mbps is not None
            ):
                return (
                    src.max_download_mbps,
                    src.max_upload_mbps,
                    src.estimated_download_mbps,
                    src.estimated_upload_mbps,
                )

    return None, None, None, None


def compute_consensus(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
) -> ConsensusVerdict:
    """Synthesize normalized live, 20m-grid, and PNRR results via the 16-row decision table."""
    live_s = live.ftth_status
    grid_s = grid.ftth_status
    pnrr_s = pnrr.ftth_status

    real_sellable_ftth: bool | None
    ftth_available: FtthAvailable
    confidence: ConfidenceLevel
    wholesalers: list[str]
    caveats: list[str] = []

    planned_op = (pnrr.planned_operator or "").strip() or None
    planned_suffix = f" ({planned_op})" if planned_op else ""
    verdict_planned_op: str | None = None

    # Precedence-ordered 16-row decision table (first matching row wins)
    if live_s == "available" and grid_s == "available":
        # Row 1
        real_sellable_ftth = True
        ftth_available = "yes"
        confidence = "high"
        wholesalers = _canonical_wholesalers(
            live.wholesalers,
            grid.wholesalers,
            pnrr.wholesalers if pnrr_s == "available" else (),
        )
    elif live_s == "available" and pnrr_s == "available":
        # Row 2 (grid_s != "available")
        real_sellable_ftth = True
        ftth_available = "yes"
        confidence = "high"
        wholesalers = _canonical_wholesalers(live.wholesalers, pnrr.wholesalers)
        if grid_s == "unavailable":
            caveats.append(
                "20m institutional grid reports non-FTTH (possible quarterly update lag vs live "
                "commercial FTTH)."
            )
    elif live_s == "available":
        # Row 3 (grid_s != "available" and pnrr_s != "available")
        real_sellable_ftth = True
        ftth_available = "yes"
        confidence = "medium"
        wholesalers = _canonical_wholesalers(live.wholesalers)
        if grid_s == "unavailable":
            caveats.append(
                "20m institutional grid reports non-FTTH (possible quarterly update lag vs live "
                "commercial FTTH)."
            )
        elif grid_s == "unknown":
            if grid.status == "not_found":
                caveats.append(
                    "20m institutional grid did not match the address; verdict relies on live "
                    "commercial check."
                )
            else:
                caveats.append(
                    "20m institutional grid was unavailable; verdict relies on live commercial "
                    "check."
                )
    elif live_s == "unavailable" and pnrr_s == "available":
        # Row 4
        real_sellable_ftth = False
        ftth_available = "yes"
        confidence = "low"
        wholesalers = _canonical_wholesalers(pnrr.wholesalers)
        caveats.append(
            f"Discrepancy: PNRR 1G reports FTTH available while live commercial check returned "
            f"{live.best_technology}; verify sellability directly with an ISP on the PNRR "
            f"operator."
        )
    elif live_s == "unavailable" and grid_s == "available" and pnrr_s == "planned":
        # Row 5
        real_sellable_ftth = False
        ftth_available = "planned"
        confidence = "medium"
        wholesalers = []
        verdict_planned_op = planned_op
        grid_ops = _format_operator_list(_canonical_wholesalers(grid.wholesalers))
        caveats.append(
            f"Neighbor 20m-grid FTTH ({grid_ops}) is present within the 20m cell, but exact "
            f"civic live check returned {live.best_technology}; PNRR 1G is planned"
            f"{planned_suffix}."
        )
    elif live_s == "unavailable" and grid_s == "available" and pnrr_s in {"unavailable", "unknown"}:
        # Row 6
        real_sellable_ftth = False
        ftth_available = "no"
        confidence = "medium"
        wholesalers = []
        grid_ops = _format_operator_list(_canonical_wholesalers(grid.wholesalers))
        caveats.append(
            f"Discrepancy: 20m institutional cell reports FTTH ({grid_ops}), but exact civic "
            f"live check returned {live.best_technology} (likely an adjacent building in the "
            f"same 20m cell or an unmapped civic number)."
        )
    elif live_s == "unavailable" and pnrr_s == "planned":
        # Row 7 (grid_s in {"unavailable", "unknown"})
        real_sellable_ftth = False
        ftth_available = "planned"
        confidence = "high"
        wholesalers = []
        verdict_planned_op = planned_op
        caveats.append(
            f"Planned PNRR 1G FTTH{planned_suffix}; current live technology is "
            f"{live.best_technology}."
        )
    elif (
        live_s == "unavailable" and grid_s == "unavailable" and pnrr_s in {"unavailable", "unknown"}
    ):
        # Row 8
        real_sellable_ftth = False
        ftth_available = "no"
        confidence = "high"
        wholesalers = []
    elif live_s == "unavailable":
        # Row 9 (grid_s == "unknown" and pnrr_s in {"unavailable", "unknown"})
        real_sellable_ftth = False
        ftth_available = "no"
        confidence = "medium"
        wholesalers = []
        caveats.append(
            "Live commercial check only (20m institutional grid unavailable or not matched)."
        )
    elif grid_s == "available" and pnrr_s == "available":
        # Row 10 (live_s == "unknown")
        real_sellable_ftth = None
        ftth_available = "yes"
        confidence = "medium"
        wholesalers = _canonical_wholesalers(grid.wholesalers, pnrr.wholesalers)
        caveats.append(
            "Live commercial check not available; verdict based on 20m institutional grid and "
            "PNRR 1G availability."
        )
    elif grid_s == "available":
        # Row 11 (live_s == "unknown" and pnrr_s != "available")
        real_sellable_ftth = None
        ftth_available = "yes"
        confidence = "medium"
        wholesalers = _canonical_wholesalers(grid.wholesalers)
        caveats.append(
            "Live commercial check not available; 20m institutional grid has 20m spatial "
            "uncertainty."
        )
        if pnrr_s == "planned":
            verdict_planned_op = planned_op
            caveats.append(
                f"PNRR Italia a 1 Giga marks this exact civic address as still planned"
                f"{planned_suffix}; the 20m institutional grid FTTH may refer to an adjacent "
                f"building."
            )
    elif pnrr_s == "available":
        # Row 12 (live_s == "unknown" and grid_s != "available")
        real_sellable_ftth = None
        ftth_available = "yes"
        confidence = "medium"
        wholesalers = _canonical_wholesalers(pnrr.wholesalers)
        caveats.append(
            "Live commercial check not available; verdict based on PNRR 1G availability."
        )
    elif pnrr_s == "planned":
        # Row 13 (live_s == "unknown" and grid_s != "available")
        real_sellable_ftth = None
        ftth_available = "planned"
        confidence = "medium"
        wholesalers = []
        verdict_planned_op = planned_op
        caveats.append(
            f"Live commercial check not available; PNRR 1G FTTH is planned{planned_suffix}."
        )
    elif grid_s == "unavailable" and pnrr_s in {"unavailable", "unknown"}:
        # Row 14 (live_s == "unknown")
        real_sellable_ftth = None
        ftth_available = "no"
        confidence = "medium"
        wholesalers = []
        caveats.append(
            "Live commercial check not available; verdict based on 20m institutional grid."
        )
    elif grid_s == "unknown" and pnrr_s == "unavailable":
        # Row 15 (live_s == "unknown")
        real_sellable_ftth = None
        ftth_available = "unknown"
        confidence = "low"
        wholesalers = []
        caveats.append(
            "Only PNRR cancellation or exclusion recorded; live commercial check and 20m "
            "institutional grid unavailable."
        )
    else:
        # Row 16 (live_s == "unknown", grid_s == "unknown", pnrr_s == "unknown")
        real_sellable_ftth = None
        ftth_available = "unknown"
        confidence = "low"
        wholesalers = []
        queried = [src for src in (live, grid, pnrr) if src.status != "skipped"]
        if queried and all(src.status == "error" for src in queried):
            caveats.append("All queried coverage sources failed or timed out.")
        elif any(src.status == "ok" for src in queried):
            caveats.append(
                "One or more sources matched the address but returned inconclusive FTTH "
                "availability."
            )
        else:
            caveats.append("No source matched the address.")

    best_technology: Technology = (
        "FTTH" if ftth_available == "yes" else _resolve_non_ftth_technology(live, grid)
    )
    max_down, max_up, est_down, est_up = _bind_speed_profile(
        ftth_available=ftth_available,
        real_sellable_ftth=real_sellable_ftth,
        best_technology=best_technology,
        live=live,
        grid=grid,
        pnrr=pnrr,
    )

    return ConsensusVerdict(
        ftth_available=ftth_available,
        real_sellable_ftth=real_sellable_ftth,
        confidence=confidence,
        best_technology=best_technology,
        wholesalers=wholesalers,
        planned_operator=verdict_planned_op,
        max_download_mbps=max_down,
        max_upload_mbps=max_up,
        estimated_download_mbps=est_down,
        estimated_upload_mbps=est_up,
        egon_id=live.egon_id or pnrr.egon_id or grid.egon_id,
        agcom_grid_20m_id=grid.grid_20m_id or live.grid_20m_id or pnrr.grid_20m_id,
        coordinates=grid.coordinates or live.coordinates or pnrr.coordinates,
        caveats=caveats,
    )


__all__ = ["compute_consensus"]
