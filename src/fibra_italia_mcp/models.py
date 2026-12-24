"""Pydantic v2 data models for fibra-italia-mcp."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from fibra_italia_mcp.normalization import is_ascii_digits, normalize_istat_code

CivicSourceName = Literal["aruba_live", "agcom_visura_20m", "connetti_pnrr_1g"]
CivicSourceKind = Literal["live_commercial", "institutional_grid_20m", "pnrr_plan"]
SourceStatus = Literal["ok", "not_found", "error", "skipped"]
FtthStatus = Literal["available", "planned", "unavailable", "unknown"]
Technology = Literal["FTTH", "FTTC", "FWA", "NONE", "UNKNOWN"]
FtthAvailable = Literal["yes", "planned", "no", "unknown"]
ConfidenceLevel = Literal["high", "medium", "low"]
ResponseStatus = Literal["ok", "ambiguous", "not_found", "invalid_input", "error"]


class Coordinates(BaseModel):
    """WGS84 geographic coordinates."""

    lat: float
    lon: float


class MunicipalityRef(BaseModel):
    """Canonical Italian municipality reference from ISTAT anagrafica."""

    codice_istat: str
    pro_com_unpadded: str = ""
    comune: str
    provincia: str
    sigla_provincia: str
    regione: str
    codice_regione: str
    codice_catastale: str

    @field_validator("codice_istat", mode="before")
    @classmethod
    def _validate_codice_istat(cls, value: str | int) -> str:
        return normalize_istat_code(value)

    @model_validator(mode="after")
    def _ensure_unpadded(self) -> MunicipalityRef:
        if not is_ascii_digits(self.codice_istat):
            raise ValueError(f"Invalid ISTAT municipality code: {self.codice_istat!r}")
        if not self.pro_com_unpadded:
            self.pro_com_unpadded = str(int(self.codice_istat))
        return self


class DisambiguationCandidate(BaseModel):
    """Candidate municipality returned when an input query is ambiguous."""

    comune: str
    provincia: str
    sigla_provincia: str
    regione: str
    codice_istat: str
    codice_catastale: str

    @field_validator("codice_istat", mode="before")
    @classmethod
    def _validate_codice_istat(cls, value: str | int) -> str:
        return normalize_istat_code(value)


class CivicSourceResult(BaseModel):
    """Vendor-agnostic civic-level result emitted by each source adapter."""

    source: CivicSourceName
    source_kind: CivicSourceKind
    status: SourceStatus
    ftth_status: FtthStatus = "unknown"
    best_technology: Technology = "UNKNOWN"
    wholesalers: list[str] = Field(default_factory=list)
    planned_operator: str | None = None
    max_download_mbps: float | None = None
    max_upload_mbps: float | None = None
    estimated_download_mbps: float | None = None
    estimated_upload_mbps: float | None = None
    egon_id: str | None = None
    grid_20m_id: str | None = None
    coordinates: Coordinates | None = None
    data_date: str | None = None
    error: str | None = None
    caveats: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class ConsensusVerdict(BaseModel):
    """Deterministic synthesized civic-address verdict across all sources."""

    ftth_available: FtthAvailable
    real_sellable_ftth: bool | None = None
    confidence: ConfidenceLevel
    best_technology: Technology = "UNKNOWN"
    wholesalers: list[str] = Field(default_factory=list)
    planned_operator: str | None = None
    max_download_mbps: float | None = None
    max_upload_mbps: float | None = None
    estimated_download_mbps: float | None = None
    estimated_upload_mbps: float | None = None
    egon_id: str | None = None
    agcom_grid_20m_id: str | None = None
    coordinates: Coordinates | None = None
    caveats: list[str] = Field(default_factory=list)


class AddressFiberResponse(BaseModel):
    """Top-level response for the check_address_fiber MCP tool."""

    status: ResponseStatus
    query: dict[str, Any] = Field(default_factory=dict)
    municipality: MunicipalityRef | None = None
    disambiguation_candidates: list[DisambiguationCandidate] = Field(default_factory=list)
    verdict: ConsensusVerdict | None = None
    sources: dict[str, CivicSourceResult] = Field(default_factory=dict)
    caveats: list[str] = Field(default_factory=list)


class AgcomMunicipalStats(BaseModel):
    """Official AGCOM municipal FTTH/broadband coverage statistics."""

    status: SourceStatus = "ok"
    ftth_coverage_desi_pct: float | None = None
    ftth_coverage_20m_pct: float | None = None
    desi_confidence: str | None = None
    resident_households: int | None = None
    ftth_households: int | None = None
    postal_addresses: int | None = None
    ftth_postal_addresses: int | None = None
    grid_20m_cells: int | None = None
    ftth_grid_20m_cells: int | None = None
    data_date: str | None = None
    dataset_title: str | None = None
    error: str | None = None
    caveats: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class ConnettiMunicipalStats(BaseModel):
    """Connetti Italia PNRR Italia a 1 Giga municipal progress statistics."""

    status: SourceStatus = "ok"
    procom_2021: str | None = None
    assigned_operator: str | None = None
    lot_id: str | None = None
    civici_total: int | None = None
    civici_connessi: int | None = None
    civici_in_esecuzione: int | None = None
    civici_da_avviare: int | None = None
    civici_annullati: int | None = None
    completion_pct: float | None = None
    data_date: str | None = None
    error: str | None = None
    caveats: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class BulMunicipalStats(BaseModel):
    """Infratel BUL white-area municipal work progress statistics."""

    status: SourceStatus = "ok"
    bul_city_id: str | None = None
    fiber_status: str | None = None
    fiber_plan_start: str | None = None
    fiber_plan_end: str | None = None
    fiber_actual_start: str | None = None
    fiber_actual_end: str | None = None
    fiber_operability_date: str | None = None
    wireless_status: str | None = None
    wireless_plan_start: str | None = None
    wireless_plan_end: str | None = None
    wireless_actual_start: str | None = None
    wireless_actual_end: str | None = None
    wireless_operability_date: str | None = None
    pcn_status: str | None = None
    error: str | None = None
    caveats: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class MunicipalityCoverageResponse(BaseModel):
    """Top-level response for the get_municipality_coverage MCP tool."""

    status: ResponseStatus
    query: dict[str, Any] = Field(default_factory=dict)
    municipality: MunicipalityRef | None = None
    disambiguation_candidates: list[DisambiguationCandidate] = Field(default_factory=list)
    agcom: AgcomMunicipalStats | None = None
    connetti: ConnettiMunicipalStats | None = None
    bul: BulMunicipalStats | None = None
    caveats: list[str] = Field(default_factory=list)


__all__ = [
    "AddressFiberResponse",
    "AgcomMunicipalStats",
    "BulMunicipalStats",
    "CivicSourceKind",
    "CivicSourceName",
    "CivicSourceResult",
    "ConfidenceLevel",
    "ConnettiMunicipalStats",
    "ConsensusVerdict",
    "Coordinates",
    "DisambiguationCandidate",
    "FtthAvailable",
    "FtthStatus",
    "MunicipalityCoverageResponse",
    "MunicipalityRef",
    "ResponseStatus",
    "SourceStatus",
    "Technology",
]
