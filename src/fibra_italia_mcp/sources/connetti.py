"""Connetti Italia PNRR Italia a 1 Giga municipal and per-comune civic adapter."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import re
import time
from collections import OrderedDict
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
    is_ascii_digits,
    normalize_iso_date,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
    street_match_score,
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

_COMUNE_ROWS_CACHE_MAXSIZE: int = 32

_LOTTO_DIGITS_RE = re.compile(r"\d+")
_MULTI_REGION_SPLIT_RE = re.compile(r"[,;/]+")
_TRAILING_CAP_RE = re.compile(r"(?:[\s,;-]+)\d{5}\s*$")
_CONNECTED_STATES: frozenset[str] = frozenset({"connesso", "attivo"})
_PLANNED_STATES: frozenset[str] = frozenset({"in esecuzione", "in progettazione", "da bando"})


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
    if norm in {
        "pa bolzano",
        "p a bolzano",
        "provincia autonoma di bolzano",
        "provincia autonoma bolzano",
        "bolzano",
        "bozen",
        "alto adige",
        "sudtirol",
    }:
        return "pa bolzano"
    if norm in {
        "pa trento",
        "p a trento",
        "provincia autonoma di trento",
        "provincia autonoma trento",
        "trento",
        "trentino",
    }:
        return "pa trento"
    if norm.startswith("trentino"):
        return "trentino alto adige"
    if norm in {"val d aosta", "valle d aosta", "vallee d aoste"} or norm.startswith(
        "valle d aosta"
    ):
        return "valle d aosta"
    return norm


def _split_lotti_regions(raw_regione: str) -> list[str]:
    """Split multi-region lotti CSV cells on ',', ';', or '/' into canonical region keys."""
    keys: list[str] = []
    for part in _MULTI_REGION_SPLIT_RE.split(raw_regione):
        cleaned = part.strip()
        if not cleaned:
            continue
        rkey = _region_key(cleaned)
        if rkey and rkey not in keys:
            keys.append(rkey)
    return keys


def _pa_key_for_municipality(
    *,
    regione: str,
    istat_regione: str = "",
    provincia: str = "",
    sigla_provincia: str = "",
) -> str | None:
    """Return 'pa bolzano' or 'pa trento' only for Trentino-Alto Adige autonomous provinces."""
    sigla_up = sigla_provincia.strip().upper()
    if sigla_up == "BZ":
        return "pa bolzano"
    if sigla_up == "TN":
        return "pa trento"

    reg_code = istat_regione.strip()
    if is_ascii_digits(reg_code) and len(reg_code) <= 2:
        reg_code = reg_code.zfill(2)
    if reg_code != "04" and _region_key(regione) not in {
        "trentino alto adige",
        "pa bolzano",
        "pa trento",
    }:
        return None

    for text in (provincia, regione):
        norm = normalize_text(text)
        if not norm:
            continue
        if (
            any(tok in norm for tok in ("bolzano", "bozen", "alto adige", "sudtirol"))
            and "trentino" not in norm
        ):
            return "pa bolzano"
        if "trento" in norm:
            return "pa trento"
    return None


def _parse_lotti_csv(
    data: bytes,
) -> tuple[
    dict[str, str],
    dict[str, list[tuple[str | None, str | None, str]]],
    dict[str, tuple[str | None, str | None]],
]:
    """Parse lotti-1g.csv into (by_lotto, by_istat_regione_entries, by_regione_name)."""
    text = _decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti lotti-1g.csv contains no header row")

    norm_to_raw: dict[str, str] = {}
    for field in reader.fieldnames:
        if field is not None:
            norm_k = normalize_text(field)
            if norm_k and norm_k not in norm_to_raw:
                norm_to_raw[norm_k] = field

    if not {"lotto", "operatore"}.issubset(norm_to_raw):
        raise ValueError("Connetti lotti-1g.csv missing required columns ('lotto', 'operatore')")

    lotto_col = norm_to_raw["lotto"]
    op_col = norm_to_raw["operatore"]
    istat_reg_col = norm_to_raw.get("istatregione") or norm_to_raw.get("istat regione")
    reg_col = norm_to_raw.get("regione")

    by_lotto: dict[str, str] = {}
    by_istat_reg: dict[str, list[tuple[str | None, str | None, str]]] = {}
    by_reg_name: dict[str, tuple[str | None, str | None]] = {}

    for raw_row in reader:
        lot_id = _normalize_lot_id((raw_row.get(lotto_col) or "").strip())
        operator = _canonicalize_operator((raw_row.get(op_col) or "").strip())
        istat_reg_raw = (raw_row.get(istat_reg_col) or "").strip() if istat_reg_col else ""
        regione_raw = (raw_row.get(reg_col) or "").strip() if reg_col else ""

        if lot_id and operator:
            by_lotto[lot_id] = operator

        if istat_reg_raw:
            for part in _MULTI_REGION_SPLIT_RE.split(istat_reg_raw):
                code = part.strip()
                if not code:
                    continue
                reg_code = code.zfill(2) if is_ascii_digits(code) and len(code) <= 2 else code
                entry = (lot_id, operator, regione_raw)
                entries = by_istat_reg.setdefault(reg_code, [])
                if entry not in entries:
                    entries.append(entry)

        if regione_raw:
            for rkey in _split_lotti_regions(regione_raw):
                by_reg_name[rkey] = (lot_id, operator)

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

    norm_to_raw: dict[str, str] = {}
    for field in reader.fieldnames:
        if field is not None:
            norm_k = normalize_text(field)
            if norm_k and norm_k not in norm_to_raw:
                norm_to_raw[norm_k] = field

    procom_col = norm_to_raw.get("procom2021") or norm_to_raw.get("pro com")
    comune_col = norm_to_raw.get("comune") or norm_to_raw.get("denominazione")
    if not (procom_col and comune_col):
        raise ValueError("Connetti comuni.csv missing required columns ('procom2021', 'comune')")

    reg_col = norm_to_raw.get("regione")
    istat_reg_col = norm_to_raw.get("istatregione") or norm_to_raw.get("istat regione")
    lotto_col = norm_to_raw.get("lotto")
    connesso_col = norm_to_raw.get("piano italia 1 giga connesso")
    in_esec_col = norm_to_raw.get("piano italia 1 giga in esecuzione")
    in_prog_col = norm_to_raw.get("piano italia 1 giga in progettazione")
    da_bando_col = norm_to_raw.get("piano italia 1 giga da bando")
    attivo_col = norm_to_raw.get("piano italia 1 giga attivo")
    annullato_col = norm_to_raw.get("piano italia 1 giga annullato")

    by_procom: dict[str, dict[str, Any]] = {}
    by_name_region: dict[tuple[str, str], dict[str, Any]] = {}

    for raw_row in reader:
        raw_procom = (raw_row.get(procom_col) or "").strip()
        if not raw_procom:
            continue
        try:
            procom_padded = normalize_istat_code(raw_procom)
        except ValueError:
            continue

        comune = (raw_row.get(comune_col) or "").strip()
        regione = (raw_row.get(reg_col) or "").strip() if reg_col else ""
        raw_istat_reg = (raw_row.get(istat_reg_col) or "").strip() if istat_reg_col else ""
        istat_reg = (
            raw_istat_reg.zfill(2)
            if is_ascii_digits(raw_istat_reg) and len(raw_istat_reg) <= 2
            else raw_istat_reg
        )

        record: dict[str, Any] = {
            "procom_padded": procom_padded,
            "procom_unpadded": str(int(procom_padded)),
            "comune": comune,
            "regione": regione,
            "istat_regione": istat_reg,
            "lotto": _normalize_lot_id(raw_row.get(lotto_col)) if lotto_col else None,
            "connesso": _parse_int(raw_row.get(connesso_col)) if connesso_col else 0,
            "in_esecuzione": _parse_int(raw_row.get(in_esec_col)) if in_esec_col else 0,
            "in_progettazione": _parse_int(raw_row.get(in_prog_col)) if in_prog_col else 0,
            "da_bando": _parse_int(raw_row.get(da_bando_col)) if da_bando_col else 0,
            "attivo": _parse_int(raw_row.get(attivo_col)) if attivo_col else 0,
            "annullato": _parse_int(raw_row.get(annullato_col)) if annullato_col else 0,
        }
        by_procom[procom_padded] = record
        if comune and regione:
            by_name_region[(normalize_text(comune), _region_key(regione))] = record

    if not by_procom:
        raise ValueError("Connetti comuni.csv contains no valid municipality rows")

    return by_procom, by_name_region


def _parse_comune_civici_csv(data: bytes) -> list[dict[str, str]]:
    """Validate and parse a per-comune Connetti CSV into normalized Piano Italia 1G rows."""
    text = _decode_csv_bytes(data)
    if not text.strip():
        raise ValueError("Connetti per-comune CSV response is empty")
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti per-comune CSV contains no header row")

    compact_to_raw: dict[str, str] = {}
    for field in reader.fieldnames:
        if field is not None:
            compact = normalize_text(field).replace(" ", "")
            if compact and compact not in compact_to_raw:
                compact_to_raw[compact] = field

    piano_col = compact_to_raw.get("pianokey")
    has_addr = bool(set(compact_to_raw) & {"indirizzo", "indirizzofull"})
    if not (piano_col and has_addr):
        raise ValueError(
            "Connetti per-comune CSV missing required columns ('pianoKey', 'indirizzo')"
        )

    keep_cols = (
        "indirizzo",
        "indirizzofull",
        "comune",
        "provincia",
        "lotto",
        "stato",
        "statooperativo1g",
        "statoesitowalkin",
        "dataattivazione",
        "codiceunivoco",
    )
    active_cols = [(k, compact_to_raw[k]) for k in keep_cols if k in compact_to_raw]

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        if (raw_row.get(piano_col) or "").strip() != CONNETTI_PIANO_1G:
            continue
        rows.append(
            {logical: (raw_row.get(raw_key) or "").strip() for logical, raw_key in active_cols}
        )
    return rows


def _strip_trailing_locality(
    full_addr: str,
    *,
    comune: str,
    provincia_sigla: str,
    row_comune: str = "",
    row_provincia: str = "",
) -> str:
    """Strip trailing comune, provincia sigla, and optional 5-digit CAP from indirizzoFull."""
    cleaned = full_addr.strip()
    if not cleaned:
        return ""

    sigle = {
        s.strip().upper()
        for s in (provincia_sigla, row_provincia)
        if s and len(s.strip()) == 2 and s.strip().isalpha()
    }
    comune_names: list[str] = []
    for raw_c in (comune, row_comune):
        if not raw_c or not raw_c.strip():
            continue
        for part in (raw_c.strip(), *(raw_c.split("/") if "/" in raw_c else ())):
            p = part.strip()
            if p and p not in comune_names:
                comune_names.append(p)
    comune_names.sort(key=len, reverse=True)

    stripped_locality = False

    # 1. Optional trailing CAP (e.g., "... ZOGNO BG 24019")
    cap_m = _TRAILING_CAP_RE.search(cleaned)
    if cap_m and ("," in cleaned or sigle or comune_names):
        candidate = cleaned[: cap_m.start()].strip(" ,;-")
        if candidate:
            cleaned = candidate
            stripped_locality = True

    # 2. Optional trailing provincia sigla (e.g. "BG" or "(BG)")
    for sigla in sigle:
        sigla_re = re.compile(
            rf"(?:[\s,;-]+\({re.escape(sigla)}\)|[\s,;-]+{re.escape(sigla)})\s*$",
            re.IGNORECASE,
        )
        m = sigla_re.search(cleaned)
        if m:
            candidate = cleaned[: m.start()].strip(" ,;-")
            if candidate:
                cleaned = candidate
                stripped_locality = True
                break

    # 3. Optional trailing CAP between comune and sigla (e.g. "... ZOGNO 24019 BG")
    if stripped_locality:
        cap_m = _TRAILING_CAP_RE.search(cleaned)
        if cap_m:
            candidate = cleaned[: cap_m.start()].strip(" ,;-")
            if candidate:
                cleaned = candidate

    # 4. Trailing comune name (strip once so "VIA MILANO 10 MILANO" keeps "VIA MILANO 10")
    for cname in comune_names:
        cname_re = re.compile(rf"[\s,;-]+{re.escape(cname)}\s*$", re.IGNORECASE)
        m = cname_re.search(cleaned)
        if m:
            candidate = cleaned[: m.start()].strip(" ,;-")
            if candidate:
                cleaned = candidate
                stripped_locality = True
                break

    # 5. Optional trailing CAP immediately before comune (e.g. "VIA FULL 12/A 24019 ZOGNO BG")
    if stripped_locality:
        cap_m = _TRAILING_CAP_RE.search(cleaned)
        if cap_m:
            candidate = cleaned[: cap_m.start()].strip(" ,;-")
            if candidate:
                cleaned = candidate

    return cleaned


def _row_priority(row: dict[str, str]) -> int:
    """Rank duplicate rows: Vendibile (4) > Connesso/Attivo (3) > planned (2) > Annullato (1)."""
    stato = (row.get("stato") or "").strip().lower()
    stato_op = (row.get("statooperativo1g") or "").strip().lower()
    walkin = (row.get("statoesitowalkin") or "").strip().lower()
    if stato_op == "vendibile":
        return 4
    if stato in _CONNECTED_STATES and stato_op != "annullato" and walkin != "inesistente":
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
        self._comuni_mtime_size: tuple[float, int] | None = None
        self._comuni_expires_at: float = 0.0
        self._pending_comuni: (
            tuple[bytes, tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]]
            | None
        ) = None

        self._lotti_digest: bytes | None = None
        self._lotti_mtime_size: tuple[float, int] | None = None
        self._lotti_expires_at: float = 0.0
        self._pending_lotti: (
            tuple[
                bytes,
                tuple[
                    dict[str, str],
                    dict[str, list[tuple[str | None, str | None, str]]],
                    dict[str, tuple[str | None, str | None]],
                ],
            ]
            | None
        ) = None

        self._pending_civici: dict[str, tuple[bytes, list[dict[str, str]]]] = {}
        self._comune_rows_cache: OrderedDict[
            str, tuple[float, tuple[float, int] | None, bytes, list[dict[str, str]]]
        ] = OrderedDict()

        self._by_procom: dict[str, dict[str, Any]] = {}
        self._by_name_region: dict[tuple[str, str], dict[str, Any]] = {}
        self._lotti_by_id: dict[str, str] = {}
        self._lotti_by_istat_reg: dict[str, list[tuple[str | None, str | None, str]]] = {}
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
        parsed = await asyncio.to_thread(_parse_comuni_csv, raw)
        self._pending_comuni = (raw, parsed)
        return raw

    async def _fetch_lotti_csv(self) -> bytes:
        raw = await self._fetch_url(CONNETTI_LOTTI_URL)
        parsed = await asyncio.to_thread(_parse_lotti_csv, raw)
        self._pending_lotti = (raw, parsed)
        return raw

    async def _fetch_comune_civici_csv(self, cache_key: str, url: str) -> bytes:
        raw = await self._fetch_url(url)
        rows = await asyncio.to_thread(_parse_comune_civici_csv, raw)
        self._pending_civici[cache_key] = (raw, rows)
        return raw

    async def _ensure_comuni_loaded(self) -> list[str]:
        if self._by_procom and time.monotonic() < self._comuni_expires_at:
            current_stat = await asyncio.to_thread(
                self._cache.get_mtime_and_size, CONNETTI_COMUNI_CACHE_KEY
            )
            if current_stat == self._comuni_mtime_size:
                return []

        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            CONNETTI_COMUNI_CACHE_KEY,
            CONNETTI_TTL_SECONDS,
            self._fetch_comuni_csv,
        )
        digest = hashlib.sha256(raw).digest()
        if self._comuni_digest != digest:
            pending = self._pending_comuni
            if pending is not None and pending[0] is raw:
                self._by_procom, self._by_name_region = pending[1]
                self._pending_comuni = None
            else:
                self._by_procom, self._by_name_region = await asyncio.to_thread(
                    _parse_comuni_csv, raw
                )
            self._comuni_digest = digest

        if not is_stale:
            stat = await asyncio.to_thread(
                self._cache.get_mtime_and_size, CONNETTI_COMUNI_CACHE_KEY
            )
            self._comuni_mtime_size = stat
            if stat is not None:
                remaining = max(0.0, CONNETTI_TTL_SECONDS - max(0.0, time.time() - stat[0]))
                self._comuni_expires_at = time.monotonic() + remaining
            else:
                self._comuni_expires_at = time.monotonic() + CONNETTI_TTL_SECONDS
        else:
            self._comuni_expires_at = 0.0
            self._comuni_mtime_size = None

        if is_stale:
            return [f"Connetti comuni.csv served from stale cache (age: {int(stale_age)}s)."]
        return []

    async def _ensure_lotti_loaded(self) -> list[str]:
        if (
            self._lotti_by_id or self._lotti_by_istat_reg or self._lotti_by_reg_name
        ) and time.monotonic() < self._lotti_expires_at:
            current_stat = await asyncio.to_thread(
                self._cache.get_mtime_and_size, CONNETTI_LOTTI_CACHE_KEY
            )
            if current_stat == self._lotti_mtime_size:
                return []

        raw, is_stale, stale_age = await self._cache.get_or_fetch(
            CONNETTI_LOTTI_CACHE_KEY,
            CONNETTI_TTL_SECONDS,
            self._fetch_lotti_csv,
        )
        digest = hashlib.sha256(raw).digest()
        if self._lotti_digest != digest:
            pending = self._pending_lotti
            if pending is not None and pending[0] is raw:
                (
                    self._lotti_by_id,
                    self._lotti_by_istat_reg,
                    self._lotti_by_reg_name,
                ) = pending[1]
                self._pending_lotti = None
            else:
                (
                    self._lotti_by_id,
                    self._lotti_by_istat_reg,
                    self._lotti_by_reg_name,
                ) = await asyncio.to_thread(_parse_lotti_csv, raw)
            self._lotti_digest = digest

        if not is_stale:
            stat = await asyncio.to_thread(self._cache.get_mtime_and_size, CONNETTI_LOTTI_CACHE_KEY)
            self._lotti_mtime_size = stat
            if stat is not None:
                remaining = max(0.0, CONNETTI_TTL_SECONDS - max(0.0, time.time() - stat[0]))
                self._lotti_expires_at = time.monotonic() + remaining
            else:
                self._lotti_expires_at = time.monotonic() + CONNETTI_TTL_SECONDS
        else:
            self._lotti_expires_at = 0.0
            self._lotti_mtime_size = None

        if is_stale:
            return [f"Connetti lotti-1g.csv served from stale cache (age: {int(stale_age)}s)."]
        return []

    def _resolve_lot_and_operator(
        self,
        *,
        lot_id: str | None,
        istat_regione: str,
        regione: str,
        provincia: str = "",
        sigla_provincia: str = "",
    ) -> tuple[str | None, str | None]:
        if lot_id and lot_id in self._lotti_by_id:
            return lot_id, self._lotti_by_id[lot_id]

        # Disambiguate P.A. Bolzano vs P.A. Trento (both share istatRegione == "04")
        pa_key = _pa_key_for_municipality(
            regione=regione,
            istat_regione=istat_regione,
            provincia=provincia,
            sigla_provincia=sigla_provincia,
        )
        if pa_key and pa_key in self._lotti_by_reg_name:
            found_lot, found_op = self._lotti_by_reg_name[pa_key]
            return lot_id or found_lot, found_op

        if istat_regione and istat_regione in self._lotti_by_istat_reg:
            entries = self._lotti_by_istat_reg[istat_regione]
            if len(entries) == 1:
                found_lot, found_op, _ = entries[0]
                return lot_id or found_lot, found_op

            # Multiple lots share this istat_regione -> match by PA/provincia/regione key
            target_keys = {k for k in (pa_key, _region_key(regione)) if k}
            matched = [
                (fl, fo)
                for fl, fo, reg_label in entries
                if set(_split_lotti_regions(reg_label)) & target_keys
            ]
            if len(matched) == 1:
                return lot_id or matched[0][0], matched[0][1]
            unique_pairs = {(fl, fo) for fl, fo, _ in entries}
            if len(unique_pairs) == 1:
                fl, fo = next(iter(unique_pairs))
                return lot_id or fl, fo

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
            provincia=municipality.provincia,
            sigla_provincia=municipality.sigla_provincia,
        )

        connessi = record["connesso"] + record["attivo"]
        in_esecuzione = record["in_esecuzione"]
        da_avviare = record["in_progettazione"] + record["da_bando"]
        annullati = record["annullato"]
        total_active = connessi + in_esecuzione + da_avviare
        completion_pct = round(100.0 * connessi / total_active, 2) if total_active > 0 else None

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

    async def _load_comune_civici_rows(
        self,
        procom_unpadded: str,
    ) -> tuple[list[dict[str, str]], bool, float]:
        """Load and cache parsed Piano Italia 1G rows for a single municipality."""
        cache_key = f"connetti_comune_{procom_unpadded}.csv"
        url = CONNETTI_COMUNE_CIVICI_URL.format(procom=procom_unpadded)

        cached_entry = self._comune_rows_cache.get(cache_key)
        if cached_entry is not None and time.monotonic() < cached_entry[0]:
            current_stat = await asyncio.to_thread(self._cache.get_mtime_and_size, cache_key)
            if current_stat == cached_entry[1]:
                self._comune_rows_cache.move_to_end(cache_key)
                return cached_entry[3], False, 0.0

        raw_csv, is_stale, stale_age = await self._cache.get_or_fetch(
            cache_key,
            CONNETTI_TTL_SECONDS,
            lambda: self._fetch_comune_civici_csv(cache_key, url),
        )
        digest = hashlib.sha256(raw_csv).digest()

        if cached_entry is not None and cached_entry[2] == digest:
            rows = cached_entry[3]
        else:
            pending = self._pending_civici.get(cache_key)
            if pending is not None and pending[0] is raw_csv:
                rows = pending[1]
                self._pending_civici.pop(cache_key, None)
            else:
                rows = await asyncio.to_thread(_parse_comune_civici_csv, raw_csv)

        if not is_stale:
            stat = await asyncio.to_thread(self._cache.get_mtime_and_size, cache_key)
            if stat is not None:
                remaining = max(0.0, CONNETTI_TTL_SECONDS - max(0.0, time.time() - stat[0]))
                expires_at = time.monotonic() + remaining
            else:
                expires_at = time.monotonic() + CONNETTI_TTL_SECONDS
            self._comune_rows_cache[cache_key] = (expires_at, stat, digest, rows)
            self._comune_rows_cache.move_to_end(cache_key)
            while len(self._comune_rows_cache) > _COMUNE_ROWS_CACHE_MAXSIZE:
                self._comune_rows_cache.popitem(last=False)

        return rows, is_stale, stale_age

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
        if procom_unpadded is None or (
            stats.status == "ok"
            and (stats.civici_total or 0) == 0
            and (stats.civici_annullati or 0) == 0
        ):
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
                caveats=list(stats.caveats),
            )

        caveats = list(stats.caveats)
        try:
            rows, is_stale, stale_age = await self._load_comune_civici_rows(procom_unpadded)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {403, 404}:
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
        best_match: dict[str, str] | None = None
        best_rank: tuple[int, bool, float] = (-1, False, -1.0)

        for norm_row in rows:
            raw_addr = norm_row.get("indirizzo", "")
            if not raw_addr:
                raw_full = norm_row.get("indirizzofull", "")
                if not raw_full:
                    continue
                raw_addr = _strip_trailing_locality(
                    raw_full,
                    comune=municipality.comune,
                    provincia_sigla=municipality.sigla_provincia,
                    row_comune=norm_row.get("comune", ""),
                    row_provincia=norm_row.get("provincia", ""),
                )
            if not raw_addr:
                continue

            parsed = parse_address_and_civico(raw_addr)
            if parsed.civic_key is None or parsed.civic_key != civic_key:
                continue
            score = street_match_score(street, parsed.street)
            if score < 0.75:
                continue

            is_exact_street_match = normalize_street(parsed.street) == target_street_norm
            rank = (_row_priority(norm_row), is_exact_street_match, score)
            if rank > best_rank:
                best_rank = rank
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
            provincia=municipality.provincia,
            sigla_provincia=municipality.sigla_provincia,
        )
        if operator is None:
            operator = stats.assigned_operator

        stato = best_match.get("stato", "")
        stato_low = stato.lower()
        stato_op = best_match.get("statooperativo1g", "")
        stato_op_low = stato_op.lower()
        walkin = best_match.get("statoesitowalkin", "")
        walkin_low = walkin.lower()
        data_att = normalize_iso_date(
            best_match.get("dataattivazione") or None,
            prefer_day_first=False,
        )
        codice_univoco = best_match.get("codiceunivoco") or None
        egon_id = (
            codice_univoco
            if codice_univoco is not None
            and is_ascii_digits(codice_univoco)
            and len(codice_univoco) >= 12
            else None
        )

        ftth_status: FtthStatus
        best_technology: Technology
        wholesalers: list[str] = []
        planned_operator: str | None = None
        max_download_mbps: float | None = None

        if stato_op_low == "vendibile" or (
            stato_low in _CONNECTED_STATES
            and stato_op_low != "annullato"
            and walkin_low != "inesistente"
        ):
            ftth_status = "available"
            best_technology = "FTTH"
            wholesalers = [operator] if operator else []
            max_download_mbps = 1000.0
        elif stato_low == "annullato" or stato_op_low == "annullato" or walkin_low == "inesistente":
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
            egon_id=egon_id,
            data_date=data_att,
            caveats=caveats,
            details={
                "codice_univoco": codice_univoco,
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
