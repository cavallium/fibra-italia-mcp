"""Connetti Italia PNRR Italia a 1 Giga municipal and per-comune civic adapter."""

from __future__ import annotations

import csv
import io
import logging
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import httpx

from fibra_italia_mcp.cache import CachedDatasetLoader, DiskCache, TTLLRUCache
from fibra_italia_mcp.models import (
    CivicSourceResult,
    ConnettiMunicipalStats,
    FtthStatus,
    MunicipalityRef,
    Technology,
)
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    CivicKey,
    bilingual_name_variants,
    canonicalize_region_name,
    canonicalize_wholesaler,
    decode_csv_bytes,
    is_ascii_digits,
    normalize_csv_headers,
    normalize_iso_date,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
    parse_italian_int,
    split_multi_region_text,
    street_match_score,
)
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, ResponseTooLargeError, fetch_bytes_limited

logger = logging.getLogger(__name__)

CONNETTI_COMUNI_URL: str = "https://connetti.italia.it/datasets/comuni.csv"
CONNETTI_LOTTI_URL: str = "https://connetti.italia.it/lotti-1g.csv"
CONNETTI_COMUNE_CIVICI_URL: str = "https://connetti.italia.it/datasets/comuni/{procom}.csv"

CONNETTI_COMUNI_CACHE_KEY: str = "connetti_comuni.csv"
CONNETTI_LOTTI_CACHE_KEY: str = "connetti_lotti_1g.csv"
CONNETTI_TTL_SECONDS: float = 24 * 3600.0
CONNETTI_PIANO_1G: str = "piano-italia-1-giga"

_COMUNE_ROWS_CACHE_MAXSIZE: int = 32
_MISSING_COMUNI_CACHE_MAXSIZE: int = 256
_MISSING_COMUNI_TTL_SECONDS: float = 900.0
_MAX_CSV_ADDRESS_LEN: int = 512
_MAX_403_SNIPPET_BYTES: int = 4096
_MISSING_CSV_CAVEAT: str = (
    "Connetti per-comune CSV was not available despite municipal PNRR records."
)

_LOTTO_DIGITS_RE = re.compile(r"\d+")
_ISTAT_REG_CODE_SPLIT_RE = re.compile(r"[,;/]+")
_TRAILING_CAP_RE = re.compile(r"(?P<sep>[\s,;-]+)\d{5}\s*$")
_CONNECTED_STATES: frozenset[str] = frozenset({"connesso", "attivo"})
_PLANNED_STATES: frozenset[str] = frozenset({"in esecuzione", "in progettazione", "da bando"})
_TAA_PA_KEYS: frozenset[str] = frozenset({"pa bolzano", "pa trento"})

# Verified post-2021 cross-region administrative transfers (Legge 84/2021, Marche -> Emilia-Romagna)
# where Connetti comuni.csv has a 0-civici stub under the new ISTAT code while PNRR 1G civici
# remain under the historic procom2021 code.
_HISTORIC_CROSS_REGION_TRANSFERS: dict[str, str] = {
    "099030": "041033",  # Montecopiolo (RN, Emilia-Romagna <- PU, Marche)
    "099031": "041060",  # Sassofeltrio (RN, Emilia-Romagna <- PU, Marche)
}

# Historic and 2026 Sardegna 3-digit ISTAT province prefixes
_SARDEGNA_PROV_CODES: frozenset[str] = frozenset(
    {
        "090",
        "091",
        "092",
        "095",
        "104",
        "105",
        "106",
        "107",
        "111",
        "112",
        "113",
        "114",
        "115",
        "116",
        "117",
        "118",
        "119",
    }
)


def _detect_delimiter(text: str) -> str:
    first_line = text.splitlines()[0] if text else ""
    return ";" if first_line.count(";") > first_line.count(",") else ","


def _normalize_lot_id(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    nums = _LOTTO_DIGITS_RE.findall(cleaned)
    if not nums:
        return cleaned
    return " & ".join(dict.fromkeys(nums))


def _parse_int(value: Any) -> int:
    parsed = parse_italian_int(value)
    return parsed if parsed is not None else 0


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
    if reg_code != "04" and canonicalize_region_name(regione) not in {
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


def _connetti_istat_region_codes_compatible(
    rec_istat_reg: str,
    muni_istat_reg: str,
    municipality: MunicipalityRef,
) -> bool:
    """Return True if Connetti and ISTAT region codes match (handling P.A. Trento code '21')."""
    if not rec_istat_reg or not muni_istat_reg or rec_istat_reg == muni_istat_reg:
        return True
    return (
        muni_istat_reg == "04"
        and rec_istat_reg == "21"
        and municipality.sigla_provincia.strip().upper() == "TN"
    )


def _connetti_region_compatible(
    rec_reg_canon: str,
    muni_reg_canon: str,
    municipality: MunicipalityRef,
    rec_istat_reg: str,
) -> bool:
    """Return True if Connetti and ISTAT canonical region names match or are compatible TAA PA."""
    if not rec_reg_canon or not muni_reg_canon or rec_reg_canon == muni_reg_canon:
        return True
    effective_istat_reg = municipality.codice_regione or rec_istat_reg
    if effective_istat_reg not in {"04", "21"}:
        return False
    pa_key = _pa_key_for_municipality(
        regione=municipality.regione,
        istat_regione="04" if effective_istat_reg == "21" else effective_istat_reg,
        provincia=municipality.provincia,
        sigla_provincia=municipality.sigla_provincia,
    )
    if not pa_key:
        return False
    if muni_reg_canon == "trentino alto adige" and rec_reg_canon in _TAA_PA_KEYS:
        return rec_reg_canon == pa_key
    if rec_reg_canon == "trentino alto adige" and muni_reg_canon in _TAA_PA_KEYS:
        return muni_reg_canon == pa_key
    return False


def _has_region_mismatch(record: dict[str, Any], municipality: MunicipalityRef) -> bool:
    rec_istat_reg = str(record["istat_regione"])
    muni_istat_reg = municipality.codice_regione
    if not _connetti_istat_region_codes_compatible(rec_istat_reg, muni_istat_reg, municipality):
        return True
    if record["regione"] and municipality.regione:
        rec_reg_canon = canonicalize_region_name(str(record["regione"]))
        muni_reg_canon = canonicalize_region_name(municipality.regione)
        if not _connetti_region_compatible(
            rec_reg_canon,
            muni_reg_canon,
            municipality,
            rec_istat_reg,
        ):
            return True
    return False


def _record_active_civici(record: dict[str, Any]) -> int:
    return (
        int(record["connesso"])
        + int(record["attivo"])
        + int(record["in_esecuzione"])
        + int(record["in_progettazione"])
        + int(record["da_bando"])
    )


def _index_lotti_row(
    *,
    lot_id: str | None,
    operator: str | None,
    istat_reg_raw: str,
    regione_raw: str,
    by_lotto: dict[str, str],
    by_istat_reg: dict[str, list[tuple[str | None, str | None, str]]],
    by_reg_name: dict[str, list[tuple[str | None, str | None]]],
) -> None:
    if lot_id and operator:
        by_lotto[lot_id] = operator
        for part_num in _LOTTO_DIGITS_RE.findall(lot_id):
            by_lotto.setdefault(part_num, operator)

    for part in _ISTAT_REG_CODE_SPLIT_RE.split(istat_reg_raw) if istat_reg_raw else ():
        code = part.strip()
        if not code:
            continue
        reg_code = code.zfill(2) if is_ascii_digits(code) and len(code) <= 2 else code
        entry = (lot_id, operator, regione_raw)
        entries = by_istat_reg.setdefault(reg_code, [])
        if entry not in entries:
            entries.append(entry)

    if regione_raw:
        pair = (lot_id, operator)
        for rkey in split_multi_region_text(regione_raw):
            reg_entries = by_reg_name.setdefault(rkey, [])
            if pair not in reg_entries:
                reg_entries.append(pair)


def _parse_lotti_csv(
    data: bytes,
) -> tuple[
    dict[str, str],
    dict[str, list[tuple[str | None, str | None, str]]],
    dict[str, list[tuple[str | None, str | None]]],
]:
    """Parse lotti-1g.csv into (by_lotto, by_istat_regione_entries, by_regione_name_entries)."""
    text = decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti lotti-1g.csv contains no header row")

    norm_to_raw = normalize_csv_headers(reader.fieldnames)
    if not {"lotto", "operatore"}.issubset(norm_to_raw):
        raise ValueError("Connetti lotti-1g.csv missing required columns ('lotto', 'operatore')")

    lotto_col = norm_to_raw["lotto"]
    op_col = norm_to_raw["operatore"]
    istat_reg_col = norm_to_raw.get("istatregione") or norm_to_raw.get("istat regione")
    reg_col = norm_to_raw.get("regione")

    by_lotto: dict[str, str] = {}
    by_istat_reg: dict[str, list[tuple[str | None, str | None, str]]] = {}
    by_reg_name: dict[str, list[tuple[str | None, str | None]]] = {}

    for raw_row in reader:
        _index_lotti_row(
            lot_id=_normalize_lot_id((raw_row.get(lotto_col) or "").strip()),
            operator=canonicalize_wholesaler((raw_row.get(op_col) or "").strip()),
            istat_reg_raw=(raw_row.get(istat_reg_col) or "").strip() if istat_reg_col else "",
            regione_raw=(raw_row.get(reg_col) or "").strip() if reg_col else "",
            by_lotto=by_lotto,
            by_istat_reg=by_istat_reg,
            by_reg_name=by_reg_name,
        )

    if not by_lotto and not by_istat_reg and not by_reg_name:
        raise ValueError("Connetti lotti-1g.csv contains no valid lot rows")

    return by_lotto, by_istat_reg, by_reg_name


def _comuni_record_rank(
    record: dict[str, Any],
    *,
    canon_regione: str,
    target_istat_reg: str = "",
) -> tuple[int, int, int, int]:
    """Rank candidate comuni.csv records sharing (comune, regione) to avoid mislabeled overrides."""
    sardegna_prov_ok = (
        1
        if canon_regione != "sardegna" or record["procom_padded"][:3] in _SARDEGNA_PROV_CODES
        else 0
    )
    istat_reg_ok = (
        1
        if not target_istat_reg
        or not record["istat_regione"]
        or record["istat_regione"] == target_istat_reg
        else 0
    )
    connessi = int(record["connesso"]) + int(record["attivo"])
    total_civici = (
        connessi
        + int(record["in_esecuzione"])
        + int(record["in_progettazione"])
        + int(record["da_bando"])
        + int(record["annullato"])
    )
    return (sardegna_prov_ok, istat_reg_ok, total_civici, connessi)


_ComuniParsed = tuple[
    dict[str, dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
]
_LottiParsed = tuple[
    dict[str, str],
    dict[str, list[tuple[str | None, str | None, str]]],
    dict[str, list[tuple[str | None, str | None]]],
]


def _parse_comuni_csv(data: bytes) -> _ComuniParsed:
    """Parse comuni.csv into indexes by zfill(6) procom2021 and (comune, region)."""
    text = decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti comuni.csv contains no header row")

    norm_to_raw = normalize_csv_headers(reader.fieldnames)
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
    by_name_region: dict[tuple[str, str], list[dict[str, Any]]] = {}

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
        existing = by_procom.get(procom_padded)
        if existing is None or _comuni_record_rank(
            record, canon_regione=canonicalize_region_name(regione)
        ) > _comuni_record_rank(
            existing, canon_regione=canonicalize_region_name(str(existing["regione"]))
        ):
            by_procom[procom_padded] = record

        norm_comune = normalize_text(comune)
        if norm_comune and regione:
            key = (norm_comune, canonicalize_region_name(regione))
            by_name_region.setdefault(key, []).append(record)

    if not by_procom:
        raise ValueError("Connetti comuni.csv contains no valid municipality rows")

    return by_procom, by_name_region


def _parse_comune_civici_csv(data: bytes) -> list[dict[str, str]]:
    """Validate and parse a per-comune Connetti CSV into normalized Piano Italia 1G rows."""
    text = decode_csv_bytes(data)
    if not text.strip():
        raise ValueError("Connetti per-comune CSV response is empty")
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    if not reader.fieldnames:
        raise ValueError("Connetti per-comune CSV contains no header row")

    compact_to_raw: dict[str, str] = {}
    for norm_k, raw_field in normalize_csv_headers(reader.fieldnames).items():
        compact = norm_k.replace(" ", "")
        if compact and compact not in compact_to_raw:
            compact_to_raw[compact] = raw_field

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

    return [
        {logical: (raw_row.get(raw_key) or "").strip() for logical, raw_key in active_cols}
        for raw_row in reader
        if (raw_row.get(piano_col) or "").strip() == CONNETTI_PIANO_1G
    ]


def _extract_normalized_token_spans(text: str) -> list[tuple[int, int, str]]:
    """Return (start, end, normalized_token) spans aligned with normalize_text()."""
    spans: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        norm_ch = normalize_text(text[i])
        if not norm_ch:
            i += 1
            continue
        start = i
        parts = [norm_ch]
        i += 1
        while i < n:
            if unicodedata.category(text[i]) == "Mn":
                i += 1
                continue
            nc = normalize_text(text[i])
            if not nc:
                break
            parts.append(nc)
            i += 1
        token = "".join(parts)
        if token:
            spans.append((start, i, token))
    return spans


def _strip_trailing_sigla(text: str, sigle: set[str]) -> str | None:
    for sigla in sigle:
        sigla_re = re.compile(
            rf"(?:[\s,;-]+\({re.escape(sigla)}\)|[\s,;-]+{re.escape(sigla)})\s*$",
            re.IGNORECASE,
        )
        m = sigla_re.search(text)
        if m:
            candidate = text[: m.start()].strip(" ,;-")
            if candidate:
                return candidate
    return None


def _strip_trailing_comune_tokens(text: str, comune_token_seqs: list[list[str]]) -> str | None:
    spans = _extract_normalized_token_spans(text)
    if not spans:
        return None
    norm_tokens = [tok for _, _, tok in spans]
    for target_seq in comune_token_seqs:
        k = len(target_seq)
        if k > 0 and len(norm_tokens) > k and norm_tokens[-k:] == target_seq:
            cut_start = spans[-k][0]
            candidate = text[:cut_start].strip(" ,;-")
            if candidate:
                return candidate
    return None


def _can_strip_trailing_cap(
    candidate: str,
    separator: str,
    sigle: set[str],
    comune_token_seqs: list[list[str]],
) -> bool:
    """Allow stripping a trailing 5-digit CAP only after comma/locality or an existing civic."""
    if "," in separator or ";" in separator:
        return True
    if _strip_trailing_sigla(candidate, sigle) is not None:
        return True
    if _strip_trailing_comune_tokens(candidate, comune_token_seqs) is not None:
        return True
    return parse_address_and_civico(candidate).civic_key is not None


def _build_locality_matchers(
    comune: str,
    provincia_sigla: str,
    row_comune: str,
    row_provincia: str,
) -> tuple[set[str], list[list[str]]]:
    sigle = {
        s.strip().upper()
        for s in (provincia_sigla, row_provincia)
        if s and len(s.strip()) == 2 and s.strip().isalpha()
    }
    if sigle & SARDEGNA_PROV_SIGLE:
        sigle |= SARDEGNA_PROV_SIGLE

    comune_variants: set[str] = set()
    for raw_c in (comune, row_comune):
        if raw_c and raw_c.strip():
            comune_variants |= bilingual_name_variants(raw_c)
    comune_token_seqs = sorted(
        (v.split() for v in comune_variants if v),
        key=lambda seq: (len(seq), sum(len(t) for t in seq)),
        reverse=True,
    )
    return sigle, comune_token_seqs


def _try_strip_trailing_cap(
    cleaned: str,
    sigle: set[str],
    comune_token_seqs: list[list[str]],
    *,
    mode: str,
) -> tuple[str, bool]:
    """Conservatively strip a trailing 5-digit CAP without deleting 5-digit civic numbers."""
    cap_m = _TRAILING_CAP_RE.search(cleaned)
    if not cap_m:
        return cleaned, False
    candidate = cleaned[: cap_m.start()].strip(" ,;-")
    if not candidate:
        return cleaned, False

    if mode == "initial":
        allowed = _can_strip_trailing_cap(candidate, cap_m.group("sep"), sigle, comune_token_seqs)
    elif mode == "after_sigla":
        allowed = (
            _strip_trailing_comune_tokens(candidate, comune_token_seqs) is not None
            or parse_address_and_civico(candidate).civic_key is not None
        )
    else:
        allowed = parse_address_and_civico(candidate).civic_key is not None

    return (candidate, True) if allowed else (cleaned, False)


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

    sigle, comune_token_seqs = _build_locality_matchers(
        comune, provincia_sigla, row_comune, row_provincia
    )

    # 1. Optional trailing CAP (only when preceded by comma/locality or existing civic number)
    cleaned, stripped_locality = _try_strip_trailing_cap(
        cleaned, sigle, comune_token_seqs, mode="initial"
    )

    # 2. Optional trailing provincia sigla (e.g. "BG" or "(BG)")
    after_sigla = _strip_trailing_sigla(cleaned, sigle)
    if after_sigla is not None:
        cleaned = after_sigla
        stripped_locality = True

    # 3. Optional trailing CAP between comune and sigla (e.g. "... ZOGNO 24019 BG")
    if stripped_locality:
        cleaned, _ = _try_strip_trailing_cap(cleaned, sigle, comune_token_seqs, mode="after_sigla")

    # 4. Trailing comune name (accent- & punctuation-normalized token comparison, strip once)
    after_comune = _strip_trailing_comune_tokens(cleaned, comune_token_seqs)
    if after_comune is not None:
        cleaned = after_comune
        stripped_locality = True

    # 5. Optional trailing CAP immediately before comune (only if candidate still has a civic)
    if stripped_locality:
        cleaned, _ = _try_strip_trailing_cap(cleaned, sigle, comune_token_seqs, mode="after_comune")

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


class _ConnettiHttpStatusError(httpx.HTTPStatusError):
    """HTTPStatusError carrying a bounded 403 body snippet for S3 XML detection."""

    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        body_snippet: str = "",
    ) -> None:
        super().__init__(message, request=request, response=response)
        self.body_snippet = body_snippet


async def _read_bounded_bytes(response: httpx.Response, max_bytes: int) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            declared_size = -1
        if declared_size > max_bytes:
            raise ResponseTooLargeError(
                f"Response Content-Length {declared_size} exceeds limit of {max_bytes} bytes"
            )

    buf = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        if len(buf) + len(chunk) > max_bytes:
            raise ResponseTooLargeError(f"Response body exceeded limit of {max_bytes} bytes")
        buf.extend(chunk)
    return bytes(buf)


def _is_s3_missing_object_403(exc: httpx.HTTPStatusError) -> bool:
    """Return True when HTTP 403 carries AWS S3 missing-object headers or XML error code."""
    response = exc.response
    if response.status_code != 403:
        return False
    headers = response.headers
    if "amazons3" in headers.get("server", "").strip().lower():
        return True
    if headers.get("x-amz-request-id") or headers.get("x-amz-id-2"):
        return True
    if isinstance(exc, _ConnettiHttpStatusError):
        body = exc.body_snippet
    else:
        try:
            body = response.text
        except (httpx.ResponseNotRead, UnicodeDecodeError):
            return False
    return "<Code>AccessDenied</Code>" in body or "<Code>NoSuchKey</Code>" in body


@dataclass(frozen=True, slots=True)
class _MunicipalityResolution:
    stats: ConnettiMunicipalStats
    procom_unpadded: str | None = None
    region_mismatch: bool = False
    is_historic_transfer: bool = False
    historic_istat_regione: str = ""
    historic_regione: str = ""


class ConnettiClient:
    """Client for Connetti Italia PNRR Italia a 1 Giga CSV datasets."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache
        self._comuni_loader: CachedDatasetLoader[_ComuniParsed] = CachedDatasetLoader(
            cache=cache,
            key=CONNETTI_COMUNI_CACHE_KEY,
            ttl_seconds=CONNETTI_TTL_SECONDS,
            parser=lambda data: _parse_comuni_csv(data),
        )
        self._lotti_loader: CachedDatasetLoader[_LottiParsed] = CachedDatasetLoader(
            cache=cache,
            key=CONNETTI_LOTTI_CACHE_KEY,
            ttl_seconds=CONNETTI_TTL_SECONDS,
            parser=lambda data: _parse_lotti_csv(data),
        )
        self._comune_loaders: OrderedDict[str, CachedDatasetLoader[list[dict[str, str]]]] = (
            OrderedDict()
        )
        self._missing_comuni_cache: TTLLRUCache[str, bool] = TTLLRUCache(
            maxsize=_MISSING_COMUNI_CACHE_MAXSIZE,
            ttl_seconds=_MISSING_COMUNI_TTL_SECONDS,
        )

        self._by_procom: dict[str, dict[str, Any]] = {}
        self._by_name_region: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._lotti_by_id: dict[str, str] = {}
        self._lotti_by_istat_reg: dict[str, list[tuple[str | None, str | None, str]]] = {}
        self._lotti_by_reg_name: dict[str, list[tuple[str | None, str | None]]] = {}

    async def _fetch_url(self, url: str) -> bytes:
        return await fetch_bytes_limited(
            self._client,
            "GET",
            url,
            max_bytes=MAX_HTTP_BYTES,
        )

    async def _fetch_comune_bytes(self, url: str) -> bytes:
        async with self._client.stream("GET", url) as response:
            if response.status_code == 403:
                snippet_buf = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=_MAX_403_SNIPPET_BYTES):
                    remaining = _MAX_403_SNIPPET_BYTES - len(snippet_buf)
                    snippet_buf.extend(chunk[:remaining])
                    if len(snippet_buf) >= _MAX_403_SNIPPET_BYTES:
                        break
                snippet = snippet_buf.decode("utf-8", errors="ignore")
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise _ConnettiHttpStatusError(
                        str(exc),
                        request=exc.request,
                        response=exc.response,
                        body_snippet=snippet,
                    ) from None
            response.raise_for_status()
            return await _read_bounded_bytes(response, MAX_HTTP_BYTES)

    async def _ensure_comuni_loaded(self) -> list[str]:
        (by_procom, by_name_region), is_stale, stale_age = await self._comuni_loader.load(
            lambda: self._fetch_url(CONNETTI_COMUNI_URL)
        )
        self._by_procom = by_procom
        self._by_name_region = by_name_region
        if is_stale:
            return [f"Connetti comuni.csv served from stale cache (age: {int(stale_age)}s)."]
        return []

    async def _ensure_lotti_loaded(self) -> list[str]:
        (by_id, by_istat_reg, by_reg_name), is_stale, stale_age = await self._lotti_loader.load(
            lambda: self._fetch_url(CONNETTI_LOTTI_URL)
        )
        self._lotti_by_id = by_id
        self._lotti_by_istat_reg = by_istat_reg
        self._lotti_by_reg_name = by_reg_name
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
            pa_pairs = self._lotti_by_reg_name[pa_key]
            if len(pa_pairs) == 1:
                found_lot, found_op = pa_pairs[0]
                return lot_id or found_lot, found_op

        if istat_regione and istat_regione in self._lotti_by_istat_reg:
            entries = self._lotti_by_istat_reg[istat_regione]
            if len(entries) == 1:
                found_lot, found_op, _ = entries[0]
                return lot_id or found_lot, found_op

            # Multiple lots share this istat_regione -> match by PA/provincia/regione key
            target_keys = {k for k in (pa_key, canonicalize_region_name(regione)) if k}
            matched = [
                (fl, fo)
                for fl, fo, reg_label in entries
                if set(split_multi_region_text(reg_label)) & target_keys
            ]
            if len(matched) == 1:
                return lot_id or matched[0][0], matched[0][1]
            unique_pairs = {(fl, fo) for fl, fo, _ in entries}
            if len(unique_pairs) == 1:
                fl, fo = next(iter(unique_pairs))
                return lot_id or fl, fo
            # Ambiguous istat_regione must never fall through to an arbitrary region-name entry
            return lot_id, None

        rkey = canonicalize_region_name(regione)
        if rkey and rkey in self._lotti_by_reg_name:
            reg_pairs = self._lotti_by_reg_name[rkey]
            if len(reg_pairs) == 1:
                found_lot, found_op = reg_pairs[0]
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

    def _lookup_historic_transfer(
        self,
        municipality: MunicipalityRef,
        *,
        is_stub: bool,
        caveats: list[str],
    ) -> dict[str, Any] | None:
        historic_procom = _HISTORIC_CROSS_REGION_TRANSFERS.get(municipality.codice_istat)
        if historic_procom is None:
            return None
        historic = self._by_procom.get(historic_procom)
        if historic is None:
            return None
        if is_stub and _record_active_civici(historic) == 0 and int(historic["annullato"]) == 0:
            return None
        prefix = (
            f"Mapped 0-civici stub {municipality.codice_istat} to historic active"
            if is_stub
            else f"Mapped {municipality.codice_istat} to historic"
        )
        caveats.append(
            f"{prefix} Connetti procom2021 {historic['procom_padded']} "
            f"({historic['regione'] or historic['istat_regione']}) following "
            "historic administrative code transfer."
        )
        return historic

    def _lookup_comuni_record(
        self,
        municipality: MunicipalityRef,
        caveats: list[str],
    ) -> tuple[dict[str, Any] | None, bool]:
        record = self._by_procom.get(municipality.codice_istat)
        if record is not None:
            if (
                _record_active_civici(record) == 0
                and int(record["annullato"]) == 0
                and not _has_region_mismatch(record, municipality)
            ):
                historic = self._lookup_historic_transfer(
                    municipality, is_stub=True, caveats=caveats
                )
                if historic is not None:
                    return historic, True
            return record, False

        historic = self._lookup_historic_transfer(municipality, is_stub=False, caveats=caveats)
        if historic is not None:
            return historic, True

        # Fallback by normalized (comune, canonical_region) for 2026 Sardegna reform codes
        canon_reg = canonicalize_region_name(municipality.regione)
        candidates = self._by_name_region.get((normalize_text(municipality.comune), canon_reg))
        if not candidates:
            return None, False

        best = max(
            candidates,
            key=lambda rec: _comuni_record_rank(
                rec,
                canon_regione=canon_reg,
                target_istat_reg=municipality.codice_regione,
            ),
        )
        caveats.append(
            f"Mapped 2026 ISTAT code {municipality.codice_istat} to historic Connetti "
            f"procom2021 {best['procom_padded']} via municipality name and region."
        )
        return best, False

    async def _resolve_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> _MunicipalityResolution:
        """Return municipal stats alongside procom2021 and historic/mismatch metadata."""
        caveats: list[str] = []
        try:
            caveats.extend(await self._ensure_comuni_loaded())
        except Exception as exc:
            logger.warning("Connetti comuni.csv fetch failed (%s)", type(exc).__name__)
            return _MunicipalityResolution(
                stats=ConnettiMunicipalStats(
                    status="error",
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

        try:
            caveats.extend(await self._ensure_lotti_loaded())
        except Exception as exc:
            logger.warning("Connetti lotti-1g.csv fetch failed (%s)", type(exc).__name__)
            caveats.append(
                f"Connetti lotti-1g.csv unavailable ({type(exc).__name__}); "
                "assigned PNRR operator may be omitted."
            )

        record, is_historic_transfer = self._lookup_comuni_record(municipality, caveats)
        if record is None:
            caveats.append(
                f"Municipality '{municipality.comune}' ({municipality.codice_istat}) not found "
                "in Connetti 2021 dataset (may be a post-2021 merged municipality or outside PNRR)."
            )
            return _MunicipalityResolution(
                stats=ConnettiMunicipalStats(status="not_found", caveats=caveats)
            )

        rec_istat_reg = str(record["istat_regione"])
        muni_istat_reg = municipality.codice_regione
        region_mismatch = (
            False if is_historic_transfer else _has_region_mismatch(record, municipality)
        )

        if region_mismatch:
            caveats.append(
                f"Upstream Connetti comuni.csv lists region '{record['regione'] or rec_istat_reg}' "
                f"(code {rec_istat_reg or 'unknown'}) for {municipality.comune} "
                f"({record['procom_padded']}), conflicting with ISTAT region "
                f"'{municipality.regione}' (code {muni_istat_reg}); "
                "resolved lot/operator using ISTAT region."
            )

        historic_istat_reg = (rec_istat_reg or muni_istat_reg) if is_historic_transfer else ""
        historic_regione = (
            (str(record["regione"]) or municipality.regione) if is_historic_transfer else ""
        )
        if is_historic_transfer:
            lot_id, operator = self._resolve_lot_and_operator(
                lot_id=record["lotto"],
                istat_regione=historic_istat_reg,
                regione=historic_regione,
                provincia="",
                sigla_provincia="",
            )
        else:
            lot_id, operator = self._resolve_lot_and_operator(
                lot_id=None if region_mismatch else record["lotto"],
                istat_regione=muni_istat_reg or rec_istat_reg,
                regione=municipality.regione or str(record["regione"]),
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
        return _MunicipalityResolution(
            stats=stats,
            procom_unpadded=str(record["procom_unpadded"]),
            region_mismatch=region_mismatch,
            is_historic_transfer=is_historic_transfer,
            historic_istat_regione=historic_istat_reg,
            historic_regione=historic_regione,
        )

    async def get_municipality_stats(
        self,
        municipality: MunicipalityRef,
    ) -> tuple[ConnettiMunicipalStats, str | None]:
        """Return municipal PNRR 1G stats and resolved unpadded procom2021 (or None)."""
        res = await self._resolve_municipality_stats(municipality)
        return res.stats, res.procom_unpadded

    def _get_comune_loader(self, cache_key: str) -> CachedDatasetLoader[list[dict[str, str]]]:
        loader = self._comune_loaders.get(cache_key)
        if loader is not None:
            self._comune_loaders.move_to_end(cache_key)
            return loader
        loader = CachedDatasetLoader(
            cache=self._cache,
            key=cache_key,
            ttl_seconds=CONNETTI_TTL_SECONDS,
            parser=lambda data: _parse_comune_civici_csv(data),
        )
        self._comune_loaders[cache_key] = loader
        while len(self._comune_loaders) > _COMUNE_ROWS_CACHE_MAXSIZE:
            self._comune_loaders.popitem(last=False)
        return loader

    async def _load_comune_civici_rows(
        self,
        procom_unpadded: str,
    ) -> tuple[list[dict[str, str]], bool, float]:
        """Load and cache parsed Piano Italia 1G rows for a single municipality."""
        cache_key = f"connetti_comune_{procom_unpadded}.csv"
        url = CONNETTI_COMUNE_CIVICI_URL.format(procom=procom_unpadded)
        loader = self._get_comune_loader(cache_key)
        return await loader.load(lambda: self._fetch_comune_bytes(url))

    @staticmethod
    def _find_best_civic_row(
        rows: list[dict[str, str]],
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> dict[str, str] | None:
        target_street_norm = normalize_street(street)
        best_match: dict[str, str] | None = None
        best_rank: tuple[int, bool, float] = (-1, False, -1.0)

        for norm_row in rows:
            raw_addr = norm_row.get("indirizzo", "")
            if raw_addr:
                if len(raw_addr) > _MAX_CSV_ADDRESS_LEN:
                    continue
            else:
                raw_full = norm_row.get("indirizzofull", "")
                if not raw_full or len(raw_full) > _MAX_CSV_ADDRESS_LEN:
                    continue
                raw_addr = _strip_trailing_locality(
                    raw_full,
                    comune=municipality.comune,
                    provincia_sigla=municipality.sigla_provincia,
                    row_comune=norm_row.get("comune", ""),
                    row_provincia=norm_row.get("provincia", ""),
                )
            if not raw_addr or len(raw_addr) > _MAX_CSV_ADDRESS_LEN:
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

        return best_match

    def _build_civic_result(
        self,
        best_match: dict[str, str],
        stats: ConnettiMunicipalStats,
        municipality: MunicipalityRef,
        caveats: list[str],
        *,
        region_mismatch: bool = False,
        is_historic_transfer: bool = False,
        historic_istat_regione: str = "",
        historic_regione: str = "",
    ) -> CivicSourceResult:
        row_lot = (
            stats.lot_id
            if region_mismatch
            else (_normalize_lot_id(best_match.get("lotto")) or stats.lot_id)
        )
        resolved_istat_reg = (
            (historic_istat_regione or municipality.codice_regione)
            if is_historic_transfer
            else municipality.codice_regione
        )
        resolved_regione = (
            (historic_regione or municipality.regione)
            if is_historic_transfer
            else municipality.regione
        )
        resolved_lot, operator = self._resolve_lot_and_operator(
            lot_id=row_lot,
            istat_regione=resolved_istat_reg,
            regione=resolved_regione,
            provincia="" if is_historic_transfer else municipality.provincia,
            sigla_provincia="" if is_historic_transfer else municipality.sigla_provincia,
        )
        if row_lot is None:
            row_lot = resolved_lot
        if operator is None:
            operator = stats.assigned_operator

        stato = best_match.get("stato", "")
        stato_low = stato.lower()
        stato_op = best_match.get("statooperativo1g", "")
        stato_op_low = stato_op.lower()
        walkin = best_match.get("statoesitowalkin", "")
        walkin_low = walkin.lower()
        data_att = normalize_iso_date(best_match.get("dataattivazione") or None)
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

    @staticmethod
    def _not_found_missing_csv(
        stats: ConnettiMunicipalStats,
        caveats: list[str],
    ) -> CivicSourceResult:
        if (stats.civici_total or 0) > 0:
            caveats.append(_MISSING_CSV_CAVEAT)
        return CivicSourceResult(
            source="connetti_pnrr_1g",
            source_kind="pnrr_plan",
            status="not_found",
            caveats=caveats,
        )

    async def check_address(
        self,
        municipality: MunicipalityRef,
        street: str,
        civic_key: CivicKey,
    ) -> CivicSourceResult:
        """Look up exact PNRR Italia a 1 Giga status for a street + CivicKey."""
        res = await self._resolve_municipality_stats(municipality)
        stats = res.stats
        procom_unpadded = res.procom_unpadded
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
        if self._missing_comuni_cache.get(procom_unpadded):
            return self._not_found_missing_csv(stats, caveats)

        try:
            rows, is_stale, stale_age = await self._load_comune_civici_rows(procom_unpadded)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404 or _is_s3_missing_object_403(exc):
                self._missing_comuni_cache.set(procom_unpadded, True)
                return self._not_found_missing_csv(stats, caveats)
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

        best_match = self._find_best_civic_row(rows, municipality, street, civic_key)
        if best_match is None:
            return CivicSourceResult(
                source="connetti_pnrr_1g",
                source_kind="pnrr_plan",
                status="not_found",
                caveats=caveats,
            )

        return self._build_civic_result(
            best_match,
            stats,
            municipality,
            caveats,
            region_mismatch=res.region_mismatch,
            is_historic_transfer=res.is_historic_transfer,
            historic_istat_regione=res.historic_istat_regione,
            historic_regione=res.historic_regione,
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
