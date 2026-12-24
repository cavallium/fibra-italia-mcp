"""Deterministic vendor-agnostic consensus synthesis for civic-address coverage."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, cast

from fibra_italia_mcp.models import (
    CivicSourceResult,
    ConfidenceLevel,
    ConsensusVerdict,
    FtthAvailable,
    Technology,
)
from fibra_italia_mcp.normalization import canonicalize_wholesaler

_NON_FTTH_ACTIVE_TECHS: frozenset[str] = frozenset({"FTTC", "FWA"})


@dataclass(frozen=True, slots=True)
class _VerdictCore:
    real_sellable_ftth: bool | None
    ftth_available: FtthAvailable
    confidence: ConfidenceLevel
    wholesalers: list[str]
    planned_operator: str | None
    caveats: list[str]


def _canonical_wholesalers(*lists: Iterable[str]) -> list[str]:
    """Canonicalize, deduplicate (case-insensitively), and sort active wholesaler names."""
    seen: dict[str, str] = {}
    for items in lists:
        for raw in items:
            cleaned = canonicalize_wholesaler(raw)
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


def _verdict_live_available(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
) -> _VerdictCore:
    """Decision table Rows 1-3 when live commercial check reports FTTH available."""
    grid_s = grid.ftth_status
    pnrr_s = pnrr.ftth_status

    if grid_s == "available":
        # Row 1
        return _VerdictCore(
            real_sellable_ftth=True,
            ftth_available="yes",
            confidence="high",
            wholesalers=_canonical_wholesalers(
                live.wholesalers,
                grid.wholesalers,
                pnrr.wholesalers if pnrr_s == "available" else (),
            ),
            planned_operator=None,
            caveats=[],
        )

    caveats: list[str] = []
    if pnrr_s == "available":
        # Row 2 (grid_s != "available")
        if grid_s == "unavailable":
            caveats.append(
                "20m institutional grid reports non-FTTH (possible quarterly update lag vs live "
                "commercial FTTH)."
            )
        return _VerdictCore(
            real_sellable_ftth=True,
            ftth_available="yes",
            confidence="high",
            wholesalers=_canonical_wholesalers(live.wholesalers, pnrr.wholesalers),
            planned_operator=None,
            caveats=caveats,
        )

    # Row 3 (grid_s != "available" and pnrr_s != "available")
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
        elif grid.status == "ok":
            caveats.append(
                "20m institutional grid matched the address but returned inconclusive FTTH "
                "availability; verdict relies on live commercial check."
            )
        else:
            caveats.append(
                "20m institutional grid was unavailable; verdict relies on live commercial check."
            )
    else:
        caveats.append(
            "20m institutional grid did not confirm FTTH; verdict relies on live commercial check."
        )

    return _VerdictCore(
        real_sellable_ftth=True,
        ftth_available="yes",
        confidence="medium",
        wholesalers=_canonical_wholesalers(live.wholesalers),
        planned_operator=None,
        caveats=caveats,
    )


def _verdict_live_unavailable(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
    planned_op: str | None,
) -> _VerdictCore:
    """Decision table Rows 4-9 when live commercial check reports FTTH unavailable."""
    grid_s = grid.ftth_status
    pnrr_s = pnrr.ftth_status
    planned_suffix = f" ({planned_op})" if planned_op else ""

    if pnrr_s == "available":
        # Row 4
        return _VerdictCore(
            real_sellable_ftth=False,
            ftth_available="yes",
            confidence="low",
            wholesalers=_canonical_wholesalers(pnrr.wholesalers),
            planned_operator=None,
            caveats=[
                (
                    f"Discrepancy: PNRR 1G reports FTTH available while live commercial check "
                    f"returned {live.best_technology}; verify sellability directly with an ISP "
                    f"on the PNRR operator."
                )
            ],
        )

    if grid_s == "available":
        grid_ops = _format_operator_list(_canonical_wholesalers(grid.wholesalers))
        if pnrr_s == "planned":
            # Row 5
            return _VerdictCore(
                real_sellable_ftth=False,
                ftth_available="planned",
                confidence="medium",
                wholesalers=[],
                planned_operator=planned_op,
                caveats=[
                    (
                        f"Neighbor 20m-grid FTTH ({grid_ops}) is present within the 20m cell, "
                        f"but exact civic live check returned {live.best_technology}; PNRR 1G "
                        f"is planned{planned_suffix}."
                    )
                ],
            )
        # Row 6
        return _VerdictCore(
            real_sellable_ftth=False,
            ftth_available="no",
            confidence="medium",
            wholesalers=[],
            planned_operator=None,
            caveats=[
                (
                    f"Discrepancy: 20m institutional cell reports FTTH ({grid_ops}), but exact "
                    f"civic live check returned {live.best_technology} (likely an adjacent "
                    f"building in the same 20m cell or an unmapped civic number)."
                )
            ],
        )

    if pnrr_s == "planned":
        # Row 7 (grid_s in {"unavailable", "unknown"})
        return _VerdictCore(
            real_sellable_ftth=False,
            ftth_available="planned",
            confidence="high",
            wholesalers=[],
            planned_operator=planned_op,
            caveats=[
                (
                    f"Planned PNRR 1G FTTH{planned_suffix}; current live technology is "
                    f"{live.best_technology}."
                )
            ],
        )

    if grid_s == "unavailable":
        # Row 8
        return _VerdictCore(
            real_sellable_ftth=False,
            ftth_available="no",
            confidence="high",
            wholesalers=[],
            planned_operator=None,
            caveats=[],
        )

    # Row 9 (grid_s == "unknown" and pnrr_s in {"unavailable", "unknown"})
    return _VerdictCore(
        real_sellable_ftth=False,
        ftth_available="no",
        confidence="medium",
        wholesalers=[],
        planned_operator=None,
        caveats=["Live commercial check only (20m institutional grid unavailable or not matched)."],
    )


def _verdict_live_planned(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
    planned_op: str | None,
) -> _VerdictCore:
    """Explicit handler for unexpected live commercial ftth_status=='planned'."""
    effective_planned_op = canonicalize_wholesaler(live.planned_operator) or planned_op
    planned_suffix = f" ({effective_planned_op})" if effective_planned_op else ""

    if pnrr.ftth_status == "available":
        return _VerdictCore(
            real_sellable_ftth=False,
            ftth_available="yes",
            confidence="low",
            wholesalers=_canonical_wholesalers(pnrr.wholesalers),
            planned_operator=effective_planned_op,
            caveats=[
                (
                    f"Discrepancy: live commercial check reports FTTH as planned{planned_suffix} "
                    f"(not yet commercially sellable) while PNRR 1G reports FTTH available."
                )
            ],
        )

    caveats = [
        (
            f"Live commercial check reports FTTH as planned{planned_suffix} "
            f"(not yet commercially sellable)."
        )
    ]
    if grid.ftth_status == "available":
        grid_ops = _format_operator_list(_canonical_wholesalers(grid.wholesalers))
        caveats.append(
            f"Neighbor 20m-grid FTTH ({grid_ops}) is present within the 20m cell, but exact civic "
            f"live commercial FTTH is not yet active."
        )
    return _VerdictCore(
        real_sellable_ftth=False,
        ftth_available="planned",
        confidence="medium",
        wholesalers=[],
        planned_operator=effective_planned_op,
        caveats=caveats,
    )


def _row16_caveat(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
) -> str:
    queried = [src for src in (live, grid, pnrr) if src.status != "skipped"]
    if queried and all(src.status == "error" for src in queried):
        return "All queried coverage sources failed or timed out."
    if any(src.status == "ok" for src in queried):
        return (
            "One or more sources matched the address but returned inconclusive FTTH availability."
        )
    return "No source matched the address."


def _verdict_live_unknown(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
    planned_op: str | None,
) -> _VerdictCore:
    """Decision table Rows 10-16 when live commercial check is unknown/skipped/errored."""
    grid_s = grid.ftth_status
    pnrr_s = pnrr.ftth_status
    planned_suffix = f" ({planned_op})" if planned_op else ""

    if grid_s == "available" and pnrr_s == "available":
        # Row 10
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="yes",
            confidence="medium",
            wholesalers=_canonical_wholesalers(grid.wholesalers, pnrr.wholesalers),
            planned_operator=None,
            caveats=[
                (
                    "Live commercial check not available; verdict based on 20m institutional "
                    "grid and PNRR 1G availability."
                )
            ],
        )

    if grid_s == "available":
        # Row 11 (pnrr_s != "available")
        caveats = [
            (
                "Live commercial check not available; 20m institutional grid has 20m spatial "
                "uncertainty."
            )
        ]
        verdict_planned_op: str | None = None
        if pnrr_s == "planned":
            verdict_planned_op = planned_op
            caveats.append(
                f"PNRR Italia a 1 Giga marks this exact civic address as still planned"
                f"{planned_suffix}; the 20m institutional grid FTTH may refer to an adjacent "
                f"building."
            )
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="yes",
            confidence="medium",
            wholesalers=_canonical_wholesalers(grid.wholesalers),
            planned_operator=verdict_planned_op,
            caveats=caveats,
        )

    if pnrr_s == "available":
        # Row 12 (grid_s != "available")
        caveats = ["Live commercial check not available; verdict based on PNRR 1G availability."]
        if grid_s == "unavailable":
            caveats.append(
                "Discrepancy: 20m institutional grid reports non-FTTH while PNRR 1G reports FTTH "
                "available (possible quarterly update lag or unverified commercial sellability)."
            )
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="yes",
            confidence="medium",
            wholesalers=_canonical_wholesalers(pnrr.wholesalers),
            planned_operator=None,
            caveats=caveats,
        )

    if pnrr_s == "planned":
        # Row 13
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="planned",
            confidence="medium",
            wholesalers=[],
            planned_operator=planned_op,
            caveats=[
                f"Live commercial check not available; PNRR 1G FTTH is planned{planned_suffix}."
            ],
        )

    if grid_s == "unavailable":
        # Row 14
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="no",
            confidence="medium",
            wholesalers=[],
            planned_operator=None,
            caveats=[
                "Live commercial check not available; verdict based on 20m institutional grid."
            ],
        )

    if pnrr_s == "unavailable":
        # Row 15 (grid_s == "unknown")
        return _VerdictCore(
            real_sellable_ftth=None,
            ftth_available="unknown",
            confidence="low",
            wholesalers=[],
            planned_operator=None,
            caveats=[
                (
                    "Only PNRR cancellation or exclusion recorded; live commercial check and "
                    "20m institutional grid unavailable."
                )
            ],
        )

    # Row 16 (live_s == "unknown", grid_s == "unknown", pnrr_s == "unknown")
    return _VerdictCore(
        real_sellable_ftth=None,
        ftth_available="unknown",
        confidence="low",
        wholesalers=[],
        planned_operator=None,
        caveats=[_row16_caveat(live, grid, pnrr)],
    )


def compute_consensus(
    live: CivicSourceResult,
    grid: CivicSourceResult,
    pnrr: CivicSourceResult,
) -> ConsensusVerdict:
    """Synthesize normalized live, 20m-grid, and PNRR results via the 16-row decision table."""
    live_s = live.ftth_status
    planned_op = canonicalize_wholesaler(pnrr.planned_operator)

    if live_s == "available":
        core = _verdict_live_available(live, grid, pnrr)
    elif live_s == "unavailable":
        core = _verdict_live_unavailable(live, grid, pnrr, planned_op)
    elif live_s == "planned":
        core = _verdict_live_planned(live, grid, pnrr, planned_op)
    else:
        core = _verdict_live_unknown(live, grid, pnrr, planned_op)

    best_technology: Technology = (
        "FTTH" if core.ftth_available == "yes" else _resolve_non_ftth_technology(live, grid)
    )
    max_down, max_up, est_down, est_up = _bind_speed_profile(
        ftth_available=core.ftth_available,
        real_sellable_ftth=core.real_sellable_ftth,
        best_technology=best_technology,
        live=live,
        grid=grid,
        pnrr=pnrr,
    )

    return ConsensusVerdict(
        ftth_available=core.ftth_available,
        real_sellable_ftth=core.real_sellable_ftth,
        confidence=core.confidence,
        best_technology=best_technology,
        wholesalers=core.wholesalers,
        planned_operator=core.planned_operator,
        max_download_mbps=max_down,
        max_upload_mbps=max_up,
        estimated_download_mbps=est_down,
        estimated_upload_mbps=est_up,
        egon_id=live.egon_id or pnrr.egon_id or grid.egon_id,
        agcom_grid_20m_id=grid.grid_20m_id or live.grid_20m_id or pnrr.grid_20m_id,
        coordinates=grid.coordinates or live.coordinates or pnrr.coordinates,
        caveats=core.caveats,
    )


__all__ = ["compute_consensus"]
