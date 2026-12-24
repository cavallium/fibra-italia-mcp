"""Connetti Italia PNRR Italia a 1 Giga municipal and per-comune civic adapter."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
from typing import Any

import httpx

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import (
    CivicSourceResult,
    ConnettiMunicipalStats,
    FtthStatus,
    MunicipalityRef,
    Technology,
)
from fibra_italia_mcp.normalization import (
    CivicKey,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
)
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, fetch_bytes_limited

logger = logging.getLogger(__name__)

CONNETTI_COMUNI_URL: str = "https://connetti.italia.it/datasets/comuni.csv"
CONNETTI_LOTTI_URL: str = "https://connetti.italia.it/lotti-1g.csv"
CONNETTI_COMUNE_CIVICI_URL: str = "https://connetti.italia.it/datasets/comuni/{procom}.csv"

CONNETTI_COMUNI_CACHE_KEY: str = "connetti_comuni.csv"
CONNETTI_LOTTI_CACHE_KEY: str = "connetti_lotti_1g.csv"
CONNETTI_TTL_SECONDS: float = 24 * 3600.0
CONNETTI_PIANO_1G: str = "piano-italia-1-giga"

_LOTTO_DIGITS_RE = re.compile(r"\d+")
_PLANNED_STATES: frozenset[str] = frozenset(
    {"in esecuzione", "in progettazione", "da bando", "attivo"}
)


def _decode_csv_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _detect_delimiter(text: str) -> str:
    first_line = text.splitlines()[0] if text else ""
    return ";" if first_line.count(";") > first_line.count(",") else ","


def _canonicalize_operator(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    if "fibercop" in low:
        return "FiberCop"
    if "open fiber" in low or "openfiber" in low:
        return "Open Fiber"
    return cleaned


def _normalize_lot_id(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    m = _LOTTO_DIGITS_RE.search(cleaned)
    return m.group(0) if m else cleaned


def _parse_int(value: Any) -> int:
    if value is None:
        return 0
    s = str(value).strip()
    if not s or s == "-":
        return 0
    try:
        return round(float(s.replace(",", ".")))
    except ValueError:
        return 0


def _region_key(regione: str) -> str:
    norm = normalize_text(regione)
    # Normalize bilingual region prefixes (e.g. Trentino-Alto Adige/Südtirol)
    if norm.startswith("trentino"):
        return "trentino alto adige"
    if norm.startswith("valle d aosta"):
        return "valle d aosta"
    return norm


def _parse_lotti_csv(
    data: bytes,
) -> tuple[
    dict[str, str],
    dict[str, tuple[str | None, str | None]],
    dict[str, tuple[str | None, str | None]],
]:
    """Parse lotti-1g.csv into (by_lotto, by_istat_regione, by_regione_name)."""
    text = _decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti lotti-1g.csv contains no header row")
    norm_fields = {normalize_text(f) for f in reader.fieldnames if f is not None}
    if not {"lotto", "operatore"}.issubset(norm_fields):
        raise ValueError(
            "Connetti lotti-1g.csv missing required columns ('lotto', 'operatore')"
        )

    by_lotto: dict[str, str] = {}
    by_istat_reg: dict[str, tuple[str | None, str | None]] = {}
    by_reg_name: dict[str, tuple[str | None, str | None]] = {}

    for raw_row in reader:
        norm = {
            normalize_text(k): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        lot_id = _normalize_lot_id(norm.get("lotto"))
        operator = _canonicalize_operator(norm.get("operatore"))
        istat_reg = norm.get("istatregione") or norm.get("istat regione") or ""
        regione = norm.get("regione") or ""

        if lot_id and operator:
            by_lotto[lot_id] = operator
        if istat_reg:
            reg_code = istat_reg.zfill(2) if istat_reg.isdigit() else istat_reg
            by_istat_reg[reg_code] = (lot_id, operator)
        if regione:
            by_reg_name[_region_key(regione)] = (lot_id, operator)

    if not by_lotto and not by_istat_reg and not by_reg_name:
        raise ValueError("Connetti lotti-1g.csv contains no valid lot rows")

    return by_lotto, by_istat_reg, by_reg_name


def _parse_comuni_csv(
    data: bytes,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Parse comuni.csv into indexes by zfill(6) procom2021 and (norm_comune, region_key)."""
    text = _decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti comuni.csv contains no header row")
    norm_fields = {normalize_text(f) for f in reader.fieldnames if f is not None}
    has_procom = bool(norm_fields & {"procom2021", "pro com"})
    has_comune = bool(norm_fields & {"comune", "denominazione"})
    if not (has_procom and has_comune):
        raise ValueError(
            "Connetti comuni.csv missing required columns ('procom2021', 'comune')"
        )

    by_procom: dict[str, dict[str, Any]] = {}
    by_name_region: dict[tuple[str, str], dict[str, Any]] = {}

    for raw_row in reader:
        norm = {
            normalize_text(k): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        raw_procom = norm.get("procom2021") or norm.get("pro com") or ""
        if not raw_procom:
            continue
        try:
            procom_padded = normalize_istat_code(raw_procom)
        except ValueError:
            continue

        comune = norm.get("comune") or norm.get("denominazione") or ""
        regione = norm.get("regione") or ""
        raw_istat_reg = norm.get("istatregione") or norm.get("istat regione") or ""
        istat_reg = raw_istat_reg.zfill(2) if raw_istat_reg.isdigit() else raw_istat_reg

        connesso = _parse_int(norm.get("piano italia 1 giga connesso"))
        in_esecuzione = _parse_int(norm.get("piano italia 1 giga in esecuzione"))
        in_progettazione = _parse_int(norm.get("piano italia 1 giga in progettazione"))
        da_bando = _parse_int(norm.get("piano italia 1 giga da bando"))
        attivo = _parse_int(norm.get("piano italia 1 giga attivo"))
        annullato = _parse_int(norm.get("piano italia 1 giga annullato"))

        record: dict[str, Any] = {
            "procom_padded": procom_padded,
            "procom_unpadded": str(int(procom_padded)),
            "comune": comune,
            "regione": regione,
            "istat_regione": istat_reg,
            "lotto": _normalize_lot_id(norm.get("lotto")),
            "connesso": connesso,
            "in_esecuzione": in_esecuzione,
            "in_progettazione": in_progettazione,
            "da_bando": da_bando,
            "attivo": attivo,
            "annullato": annullato,
        }
        by_procom[procom_padded] = record
        if comune and regione:
            by_name_region[(normalize_text(comune), _region_key(regione))] = record

    if not by_procom:
        raise ValueError("Connetti comuni.csv contains no valid municipality rows")

    return by_procom, by_name_region


def _validate_comune_civici_csv(data: bytes) -> None:
    """Validate that a per-comune Connetti CSV has required civic header columns."""
    text = _decode_csv_bytes(data)
    if not text.strip():
        raise ValueError("Connetti per-comune CSV response is empty")
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti per-comune CSV contains no header row")
    norm_fields = {
        normalize_text(f).replace(" ", "") for f in reader.fieldnames if f is not None
    }
    has_piano = "pianokey" in norm_fields
    has_addr = bool(norm_fields & {"indirizzo", "indirizzofull"})
    if not (has_piano and has_addr):
        raise ValueError(
            "Connetti per-comune CSV missing required columns ('pianoKey', 'indirizzo')"
        )


def _row_priority(row: dict[str, str]) -> int:
    """Prefer Vendibile/Connesso over planned over Annullato when duplicate civico rows exist."""
    stato = (row.get("stato") or "").strip().lower()
    stato_op = (row.get("statooperativo1g") or "").strip().lower()
    walkin = (row.get("statoesitowalkin") or "").strip().lower()
    if stato_op == "vendibile" or (
        stato == "connesso" and stato_op != "annullato" and walkin != "inesistente"
    ):
        return 3
    if stato in _PLANNED_STATES and stato_op != "annullato" and walkin != "inesistente":
        return 2
    if stato == "annullato" or stato_op == "annullato" or walkin == "inesistente":
        return 1
    return 0


class ConnettiClient:
    """Client for Connetti Italia PNRR Italia a 1 Giga CSV datasets."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache
        self._comuni_digest: bytes | None = None
        self._lotti_digest: bytes | None = None
        self._by_procom: dict[str, dict[str, Any]] = {}
        self._by_name_region: dict[tuple[str, str], dict[str, Any]] = {}
        self._lotti_by_id: dict[str, str] = {}
        self._lotti_by_istat_reg: dict[str, tuple[str | None, str | None]] = {}
        self._lotti_by_reg_name: dict[str, tuple[str | None, str | None]] = {}

    async def _fetch_url(self, url: str) -> bytes:
        return await fetch_bytes_limited(
            self._client,
            "GET",
            url,
            max_bytes=MAX_HTTP_BYTES,
        )

    async def _fetch_comuni_csv(self) -> bytes:
        raw = await self._fetch_url(CONNETTI_COMUNI_URL)
        _parse_comuni_csv(raw)
        return raw

    async def _fetch_lotti_csv(self) -> bytes:
        raw = await self._fetch_url(CONNETTI_LOTTI_URL)
        _parse_lotti_csv(raw)
        return raw

    async def _fetch_comune_civici_csv(self, url: str) -> bytes:
        raw = await self._fetch_url(url)
        _validate_comune_civici_csv(raw)
        return raw

    async def _ensure_comuni_loaded(self) -> list[str]:
        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            CONNETTI_COMUNI_CACHE_KEY,
            CONNETTI_TTL_SECONDS,
            self._fetch_comuni_csv,
        )
        digest = hashlib.sha256(raw).digest()
        if self._comuni_digest != digest:
            self._by_procom, self._by_name_region = _parse_comuni_csv(raw)
            self._comuni_digest = digest

        if is_stale:
            return [
                f"Connetti comuni.csv served from stale cache (age: {int(stale_age)}s)."
            ]
        return []

    async def _ensure_lotti_loaded(self) -> list[str]:
        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            CONNETTI_LOTTI_CACHE_KEY,
            CONNETTI_TTL_SECONDS,
            self._fetch_lotti_csv,
        )
        digest = hashlib.sha256(raw).digest()
        if self._lotti_digest != digest:
            (
                self._lotti_by_id,
                self._lotti_by_istat_reg,
                self._lotti_by_reg_name,
            ) = _parse_lotti_csv(raw)
            self._lotti_digest = digest

        if is_stale:
            return [
                f"Connetti lotti-1g.csv served from stale cache (age: {int(stale_age)}s)."
            ]
        return []

    def _resolve_lot_and_operator(
        self,
        *,
        lot_id: str | None,
        istat_regione: str,
        regione: str,
    ) -> tuple[str | None, str | None]:
        if lot_id and lot_id in self._lotti_by_id:
            return lot_id, self._lotti_by_id[lot_id]
        if istat_regione and istat_regione in self._lotti_by_istat_reg:
            found_lot, found_op = self._lotti_by_istat_reg[istat_regione]
            return lot_id or found_lot, found_op
        rkey = _region_key(regione)
        if rkey and rkey in self._lotti_by_reg_name:
            found_lot, found_op = self._lotti_by_reg_name[rkey]
            return lot_id or found_lot, found_op
        return lot_id, None

    async def resolve_historic_code(self, code: str) -> tuple[str, str] | None:
        """Resolve a pre-2026 procom2021 ISTAT code to (comune, regione) via comuni.csv."""
        try:
            normalized = normalize_istat_code(code)
        except ValueError:
            return None
        try:
            await self._ensure_comuni_loaded()
        except Exception as exc:
            logger.warning(
                "Connetti historic code lookup failed (%s)",
                type(exc).__name__,
            )
            return None
        record = self._by_procom.get(normalized)
        if record is None:
            return None
        return str(record["comune"]), str(record["regione"])

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> tuple[ConnettiMunicipalStats, str | None]:
        """Return municipal PNRR 1G stats and resolved unpadded procom2021 (or None)."""
        caveats: list[str] = []
        try:
            caveats.extend(await self._ensure_comuni_loaded())
            caveats.extend(await self._ensure_lotti_loaded())
        except Exception as exc:
            logger.warning("Connetti municipal fetch failed (%s)", type(exc).__name__)
            return (
                ConnettiMunicipalStats(
                    status="error",
                    error=f"{type(exc).__name__}: {exc}",
                ),
                None,
            )

        record = self._by_procom.get(municipality.codice_istat)
        if record is None:
            # Fallback by normalized (comune, regione) for 2026 Sardegna reform codes
            key = (normalize_text(municipality.comune), _region_key(municipality.regione))
            record = self._by_name_region.get(key)
            if record is not None:
                caveats.append(
                    f"Mapped 2026 ISTAT code {municipality.codice_istat} to historic Connetti "
                    f"procom2021 {record['procom_padded']} via municipality name and region."
                )

        if record is None:
            caveats.append(
                f"Municipality '{municipality.comune}' ({municipality.codice_istat}) not found "
                "in Connetti 2021 dataset (may be a post-2021 merged municipality or outside PNRR)."
            )
            return ConnettiMunicipalStats(status="not_found", caveats=caveats), None

        lot_id, operator = self._resolve_lot_and_operator(
            lot_id=record["lotto"],
            istat_regione=record["istat_regione"] or municipality.codice_regione,
            regione=record["regione"] or municipality.regione,
        )

        connessi = record["connesso"] + record["attivo"]
        in_esecuzione = record["in_esecuzione"]
        da_avviare = record["in_progettazione"] + record["da_bando"]
        annullati = record["annullato"]
        total_active = connessi + in_esecuzione + da_avviare
        completion_pct = (
            round(100.0 * connessi / total_active, 2) if total_active > 0 else None
        )

        stats = ConnettiMunicipalStats(
            status="ok",
            procom_2021=record["procom_padded"],
            assigned_operator=operator,
            lot_id=lot_id,
            civici_total=total_active,
            civici_connessi=connessi,
            civici_in_esecuzione=in_esecuzione,
            civici_da_avviare=da_avviare,
            civici_annullati=annullati,
            completion_pct=completion_pct,
            caveats=caveats,
            details={
                "connesso": record["connesso"],
                "attivo": record["attivo"],
                "in_progettazione": record["in_progettazione"],
                "da_bando": record["da_bando"],
            },
        )
        return stats, str(record["procom_unpadded"])

    async def check_address(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> CivicSourceResult:
        """Look up exact PNRR Italia a 1 Giga status for a street + CivicKey."""
        stats, procom_unpadded = await self.get_municipality_stats(municipality)
        if stats.status == "error":
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="error",
                error=stats.error,
            )
        if procom_unpadded is None:
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
                caveats=list(stats.caveats),
            )

        caveats = list(stats.caveats)
        cache_key = f"connetti_comune_{procom_unpadded}.csv"
        url = CONNETTI_COMUNE_CIVICI_URL.format(procom=procom_unpadded)

        try:
            raw_csv, is_stale, stale_age = await self._cache.get_or_fetch(
                cache_key,
                CONNETTI_TTL_SECONDS,
                lambda: self._fetch_comune_civici_csv(url),
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return CivicSourceResult(
                    source="connetti_pnrr_1g",
                    source_kind="pnrr_plan",
                    status="not_found",
                    caveats=caveats,
                )
            logger.warning("Connetti per-comune fetch failed (%s)", type(exc).__name__)
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("Connetti per-comune fetch failed (%s)", type(exc).__name__)
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        if is_stale:
            caveats.append(
                f"Connetti per-comune dataset served from stale cache (age: {int(stale_age)}s)."
            )

        target_street_norm = normalize_street(street)
        text = _decode_csv_bytes(raw_csv)
        reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))

        best_match: dict[str, str] | None = None
        best_priority = -1

        for raw_row in reader:
            norm_row = {
                normalize_text(k).replace(" ", ""): (v or "").strip()
                for k, v in raw_row.items()
                if k is not None
            }
            if norm_row.get("pianokey") != CONNETTI_PIANO_1G:
                continue

            raw_addr = norm_row.get("indirizzo") or norm_row.get("indirizzofull") or ""
            if not raw_addr:
                continue

            parsed = parse_address_and_civico(raw_addr)
            if parsed.civic_key is None or parsed.civic_key != civic_key:
                continue
            if normalize_street(parsed.street) != target_street_norm:
                continue

            prio = _row_priority(norm_row)
            if prio > best_priority:
                best_priority = prio
                best_match = norm_row

        if best_match is None:
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
                caveats=caveats,
            )

        row_lot = _normalize_lot_id(best_match.get("lotto")) or stats.lot_id
        _, operator = self._resolve_lot_and_operator(
            lot_id=row_lot,
            istat_regione=municipality.codice_regione,
            regione=municipality.regione,
        )
        if operator is None:
            operator = stats.assigned_operator

        stato = best_match.get("stato", "")
        stato_low = stato.lower()
        stato_op = best_match.get("statooperativo1g", "")
        stato_op_low = stato_op.lower()
        walkin = best_match.get("statoesitowalkin", "")
        walkin_low = walkin.lower()
        data_att = best_match.get("dataattivazione") or None

        ftth_status: FtthStatus
        best_technology: Technology
        wholesalers: list[str] = []
        planned_operator: str | None = None
        max_download_mbps: float | None = None

        if stato_op_low == "vendibile" or (
            stato_low == "connesso"
            and stato_op_low != "annullato"
            and walkin_low != "inesistente"
        ):
            ftth_status = "available"
            best_technology = "FTTH"
            wholesalers = [operator] if operator else []
            max_download_mbps = 1000.0
        elif (
            stato_low == "annullato"
            or stato_op_low == "annullato"
            or walkin_low == "inesistente"
        ):
            ftth_status = "unavailable"
            best_technology = "UNKNOWN"
            caveats.append(
                f"PNRR Italia a 1 Giga address marked cancelled/excluded "
                f"(stato='{stato}', statoOperativo1G='{stato_op}', walkin='{walkin}')."
            )
        elif stato_low in _PLANNED_STATES:
            ftth_status = "planned"
            best_technology = "UNKNOWN"
            planned_operator = operator
        else:
            ftth_status = "unknown"
            best_technology = "UNKNOWN"

        return CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="ok",
            ftth_status=ftth_status,
            best_technology=best_technology,
            wholesalers=wholesalers,
            planned_operator=planned_operator,
            max_download_mbps=max_download_mbps,
            data_date=data_att,
            caveats=caveats,
            details={
                "codice_univoco": best_match.get("codiceunivoco") or None,
                "lotto": row_lot,
                "stato": stato or None,
                "stato_operativo_1g": stato_op or None,
                "stato_esito_walkin": walkin or None,
                "indirizzo": best_match.get("indirizzo") or None,
                "procom_2021": stats.procom_2021,
            },
        )


__all__ = [
    "CONNETTI_COMUNE_CIVICI_URL",
    "CONNETTI_COMUNI_CACHE_KEY",
    "CONNETTI_COMUNI_URL",
    "CONNETTI_LOTTI_CACHE_KEY",
    "CONNETTI_LOTTI_URL",
    "CONNETTI_PIANO_1G",
    "CONNETTI_TTL_SECONDS",
    "ConnettiClient",
]
