"""ISTAT Italian municipality anagrafica (.xlsx) repository adapter."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
import zipfile
from typing import Any

import httpx
import openpyxl  # type: ignore[import-untyped]

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.models import DisambiguationCandidate, MunicipalityRef
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    SARDEGNA_PROVINCE_NAMES,
    bilingual_name_variants,
    canonicalize_region_name,
    is_ascii_digits,
    normalize_istat_code,
    normalize_text,
)
from fibra_italia_mcp.sources import MAX_HTTP_BYTES, fetch_bytes_limited

logger = logging.getLogger(__name__)

ISTAT_XLSX_URL: str = (
    "https://www.istat.it/storage/codici-unita-amministrative/Elenco-comuni-italiani.xlsx"
)
ISTAT_CACHE_KEY: str = "istat_elenco_comuni.xlsx"
ISTAT_TTL_SECONDS: float = 7 * 24 * 3600.0
MAX_XLSX_UNCOMPRESSED_BYTES: int = 25 * 1024 * 1024  # 25 MB zip-bomb cap
MAX_XLSX_MEMBERS: int = 100

_CADASTRAL_RE = re.compile(r"^[A-Za-z]\d{3}$")

_CITY_ALIAS_PREPOSITIONS: frozenset[str] = frozenset(
    {"di", "d", "de", "dei", "del", "della", "dell", "nell", "nella", "sul", "sulla"}
)

_REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {
        "codice_istat",
        "comune",
        "sigla_provincia",
        "provincia",
        "regione",
        "codice_catastale",
        "codice_regione",
    }
)


_ZIP_READ_CHUNK_BYTES: int = 64 * 1024  # 64 KB streaming chunk size


class ZipBombError(ValueError):
    """Raised when an XLSX archive exceeds safe uncompressed size or member count limits."""


def validate_xlsx_zip_bytes(
    data: bytes,
    *,
    max_uncompressed_bytes: int = MAX_XLSX_UNCOMPRESSED_BYTES,
    max_members: int = MAX_XLSX_MEMBERS,
) -> None:
    """Inspect ZIP central directory and stream member bytes to defeat zip bombs."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > max_members:
                raise ZipBombError(
                    f"ISTAT XLSX archive has {len(infos)} member entries (limit: {max_members})"
                )
            total_uncompressed = sum(info.file_size for info in infos)
            if total_uncompressed > max_uncompressed_bytes:
                raise ZipBombError(
                    f"ISTAT XLSX uncompressed size {total_uncompressed} bytes "
                    f"exceeds limit of {max_uncompressed_bytes} bytes"
                )
            actual_total = 0
            for info in infos:
                with zf.open(info, "r") as member:
                    while True:
                        chunk = member.read(_ZIP_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed_bytes:
                            raise ZipBombError(
                                "ISTAT XLSX actual decompressed size exceeded "
                                f"limit of {max_uncompressed_bytes} bytes"
                            )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ISTAT XLSX archive: {exc}") from exc


def _cell_to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _map_header_row(row: tuple[Any, ...]) -> dict[str, int]:
    """Map logical field names to column indices from a normalized header row."""
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(row):
        norm = normalize_text(_cell_to_str(cell))
        if not norm:
            continue
        if norm == "codice comune formato alfanumerico":
            mapping["codice_istat"] = idx
        elif norm == "denominazione in italiano":
            mapping["comune"] = idx
        elif norm == "denominazione italiana e straniera":
            mapping["bilingual_name"] = idx
        elif norm == "sigla automobilistica":
            mapping["sigla_provincia"] = idx
        elif norm.startswith("denominazione dell unita territoriale sovracomunale"):
            mapping["provincia"] = idx
        elif norm == "denominazione regione":
            mapping["regione"] = idx
        elif norm == "codice catastale del comune":
            mapping["codice_catastale"] = idx
        elif norm == "codice regione":
            mapping["codice_regione"] = idx
    return mapping


def _parse_istat_xlsx(
    data: bytes,
    *,
    validate: bool = True,
) -> tuple[list[MunicipalityRef], list[tuple[str, MunicipalityRef]]]:
    """Parse validated ISTAT XLSX bytes into MunicipalityRef records and bilingual aliases."""
    if validate:
        validate_xlsx_zip_bytes(data)

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        ws = wb.active
        if ws is None:
            raise ValueError("ISTAT XLSX workbook contains no active worksheet")

        row_iter = ws.iter_rows(values_only=True)
        col_map: dict[str, int] = {}
        best_map: dict[str, int] = {}

        for _ in range(5):
            try:
                candidate_row = next(row_iter)
            except StopIteration:
                break
            mapped = _map_header_row(candidate_row)
            if len(mapped) > len(best_map):
                best_map = mapped
            if _REQUIRED_COLUMNS.issubset(mapped):
                col_map = mapped
                break

        if not _REQUIRED_COLUMNS.issubset(col_map):
            missing = sorted(_REQUIRED_COLUMNS - set(best_map))
            raise ValueError(f"Missing required ISTAT XLSX columns: {missing}")

        municipalities: list[MunicipalityRef] = []
        bilingual_entries: list[tuple[str, MunicipalityRef]] = []
        bilingual_idx = col_map.get("bilingual_name")
        max_idx = max(col_map.values())

        for raw_row in row_iter:
            if not raw_row:
                continue
            row = (
                tuple(raw_row) + (None,) * (max_idx + 1 - len(raw_row))
                if len(raw_row) <= max_idx
                else raw_row
            )

            raw_istat = _cell_to_str(row[col_map["codice_istat"]])
            comune = _cell_to_str(row[col_map["comune"]])
            if not raw_istat or not comune:
                continue

            try:
                codice_istat = normalize_istat_code(raw_istat)
            except ValueError:
                continue

            raw_reg_code = _cell_to_str(row[col_map["codice_regione"]])
            codice_regione = (
                raw_reg_code.zfill(2)
                if is_ascii_digits(raw_reg_code) and len(raw_reg_code) <= 2
                else raw_reg_code
            )

            ref = MunicipalityRef(
                codice_istat=codice_istat,
                comune=comune,
                provincia=_cell_to_str(row[col_map["provincia"]]),
                sigla_provincia=_cell_to_str(row[col_map["sigla_provincia"]]).upper(),
                regione=_cell_to_str(row[col_map["regione"]]),
                codice_regione=codice_regione,
                codice_catastale=_cell_to_str(row[col_map["codice_catastale"]]).upper(),
            )
            municipalities.append(ref)

            if bilingual_idx is not None:
                bilingual_raw = _cell_to_str(row[bilingual_idx])
                if bilingual_raw:
                    bilingual_entries.append((bilingual_raw, ref))

        if not municipalities:
            raise ValueError("ISTAT XLSX workbook contains no valid municipality rows")

        return municipalities, bilingual_entries
    finally:
        wb.close()


_TAA_PA_KEYS: frozenset[str] = frozenset({"pa bolzano", "pa trento"})


def _regions_match(a: str, b: str) -> bool:
    ca = canonicalize_region_name(a)
    cb = canonicalize_region_name(b)
    if not ca or not cb:
        return False
    if ca == cb or ca.startswith(cb) or cb.startswith(ca):
        return True
    return (ca == "trentino alto adige" and cb in _TAA_PA_KEYS) or (
        cb == "trentino alto adige" and ca in _TAA_PA_KEYS
    )


def _strip_city_prepositions(norm_name: str) -> str:
    """Strip common Italian prepositions from a normalized municipality name for fallback lookup."""
    kept = [tok for tok in norm_name.split() if tok not in _CITY_ALIAS_PREPOSITIONS]
    return " ".join(kept)


def _append_unique_ref(
    index: dict[str, list[MunicipalityRef]], key: str, ref: MunicipalityRef
) -> None:
    if not key:
        return
    entries = index.setdefault(key, [])
    if ref not in entries:
        entries.append(ref)


def _to_candidate(ref: MunicipalityRef) -> DisambiguationCandidate:
    return DisambiguationCandidate(
        comune=ref.comune,
        provincia=ref.provincia,
        sigla_provincia=ref.sigla_provincia,
        regione=ref.regione,
        codice_istat=ref.codice_istat,
        codice_catastale=ref.codice_catastale,
    )


def _provincia_matches(candidate: MunicipalityRef, prov_upper: str, prov_norm: str) -> bool:
    """Match provincia sigla, full normalized name, or any bilingual '/'-split segment."""
    if candidate.sigla_provincia.upper() == prov_upper:
        return True
    return prov_norm in bilingual_name_variants(candidate.provincia)


def _filter_by_provincia(
    candidates: list[MunicipalityRef],
    prov_raw: str,
    caveats: list[str],
) -> list[MunicipalityRef]:
    """Filter municipality candidates by province sigla/name with bounded Sardegna fallback."""
    prov_upper = prov_raw.upper()
    prov_norm = normalize_text(prov_raw)

    strict_matches = [c for c in candidates if _provincia_matches(c, prov_upper, prov_norm)]
    if strict_matches:
        return strict_matches

    if prov_upper in SARDEGNA_PROV_SIGLE or prov_norm in SARDEGNA_PROVINCE_NAMES:
        sardegna_matches = [
            c
            for c in candidates
            if normalize_text(c.regione) == "sardegna"
            and c.sigla_provincia.upper() in SARDEGNA_PROV_SIGLE
        ]
        if len(sardegna_matches) == 1:
            caveats.append(
                f"Matched provincia '{prov_raw}' to 2026 Sardegna province sigla "
                f"'{sardegna_matches[0].sigla_provincia}' under Sardegna province reform."
            )
        return sardegna_matches

    return []


class IstatRepository:
    """Loads, caches, indexes, and resolves Italian municipalities from ISTAT XLSX."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._cache = cache
        self._loaded_digest: bytes | None = None
        self._loaded_mtime_size: tuple[float, int] | None = None
        self._loaded_expires_at: float = 0.0
        self._by_istat: dict[str, MunicipalityRef] = {}
        self._by_catastale: dict[str, MunicipalityRef] = {}
        self._by_name: dict[str, list[MunicipalityRef]] = {}
        self._by_bilingual: dict[str, list[MunicipalityRef]] = {}
        self._by_compact: dict[str, list[MunicipalityRef]] = {}
        self._by_alias: dict[str, list[MunicipalityRef]] = {}

    async def _fetch_raw_xlsx(
        self,
    ) -> tuple[bytes, tuple[list[MunicipalityRef], list[tuple[str, MunicipalityRef]]]]:
        raw = await fetch_bytes_limited(
            self._client,
            "GET",
            ISTAT_XLSX_URL,
            max_bytes=MAX_HTTP_BYTES,
        )
        # Validate archive safety and workbook schema once in worker thread before persisting
        parsed = await asyncio.to_thread(_parse_istat_xlsx, raw, validate=True)
        return raw, parsed

    def _apply_parsed_index(
        self,
        parsed: tuple[list[MunicipalityRef], list[tuple[str, MunicipalityRef]]],
        digest: bytes,
    ) -> None:
        municipalities, bilingual_entries = parsed

        by_istat: dict[str, MunicipalityRef] = {}
        by_catastale: dict[str, MunicipalityRef] = {}
        by_name: dict[str, list[MunicipalityRef]] = {}
        by_bilingual: dict[str, list[MunicipalityRef]] = {}
        by_compact: dict[str, list[MunicipalityRef]] = {}
        by_alias: dict[str, list[MunicipalityRef]] = {}

        for ref in municipalities:
            by_istat[ref.codice_istat] = ref
            if ref.codice_catastale:
                by_catastale[ref.codice_catastale] = ref
            norm_name = normalize_text(ref.comune)
            if norm_name:
                by_name.setdefault(norm_name, []).append(ref)
                _append_unique_ref(by_compact, norm_name.replace(" ", ""), ref)
                _append_unique_ref(by_alias, _strip_city_prepositions(norm_name), ref)

        for bilingual_raw, ref in bilingual_entries:
            for variant in bilingual_name_variants(bilingual_raw):
                _append_unique_ref(by_bilingual, variant, ref)
                _append_unique_ref(by_compact, variant.replace(" ", ""), ref)
                _append_unique_ref(by_alias, _strip_city_prepositions(variant), ref)

        self._by_istat = by_istat
        self._by_catastale = by_catastale
        self._by_name = by_name
        self._by_bilingual = by_bilingual
        self._by_compact = by_compact
        self._by_alias = by_alias
        self._loaded_digest = digest

    async def ensure_loaded(self) -> list[str]:
        """Ensure the ISTAT index is loaded and return any staleness caveats."""
        if self._by_istat and time.monotonic() < self._loaded_expires_at:
            current_stat = await asyncio.to_thread(self._cache.get_mtime_and_size, ISTAT_CACHE_KEY)
            if current_stat == self._loaded_mtime_size:
                return []

        fetched: list[
            tuple[bytes, tuple[list[MunicipalityRef], list[tuple[str, MunicipalityRef]]]]
        ] = []

        async def _fetch_and_capture() -> bytes:
            raw, parsed_payload = await self._fetch_raw_xlsx()
            fetched.append((raw, parsed_payload))
            return raw

        raw_bytes, is_stale, stale_age = await self._cache.get_or_fetch(
            ISTAT_CACHE_KEY,
            ISTAT_TTL_SECONDS,
            _fetch_and_capture,
        )
        digest = hashlib.sha256(raw_bytes).digest()
        if self._loaded_digest != digest:
            if fetched and fetched[0][0] is raw_bytes:
                parsed = fetched[0][1]
            else:
                parsed = await asyncio.to_thread(_parse_istat_xlsx, raw_bytes, validate=True)
            self._apply_parsed_index(parsed, digest)

        if not is_stale:
            stat = await asyncio.to_thread(self._cache.get_mtime_and_size, ISTAT_CACHE_KEY)
            self._loaded_mtime_size = stat
            if stat is not None:
                remaining = max(0.0, ISTAT_TTL_SECONDS - max(0.0, time.time() - stat[0]))
                self._loaded_expires_at = time.monotonic() + remaining
            else:
                self._loaded_expires_at = time.monotonic() + ISTAT_TTL_SECONDS
        else:
            self._loaded_expires_at = 0.0
            self._loaded_mtime_size = None

        caveats: list[str] = []
        if is_stale:
            caveats.append(
                f"ISTAT municipality dataset served from stale cache (age: {int(stale_age)}s)."
            )
        return caveats

    def _lookup_name_candidates(self, norm_name: str) -> list[MunicipalityRef]:
        """Look up candidates: exact -> bilingual -> compact -> preposition-stripped."""
        exact = self._by_name.get(norm_name)
        if exact:
            return exact
        bilingual = self._by_bilingual.get(norm_name)
        if bilingual:
            return bilingual
        compact = self._by_compact.get(norm_name.replace(" ", ""))
        if compact:
            return compact
        alias_key = _strip_city_prepositions(norm_name)
        if alias_key:
            return self._by_alias.get(alias_key) or []
        return []

    async def get_by_istat(self, code: str | int) -> MunicipalityRef | None:
        """Look up a municipality directly by its 4-to-6 digit ISTAT code."""
        await self.ensure_loaded()
        try:
            normalized = normalize_istat_code(code)
        except ValueError:
            return None
        return self._by_istat.get(normalized)

    async def resolve_by_name_and_region(
        self,
        name: str,
        regione: str,
    ) -> MunicipalityRef | None:
        """Resolve a municipality uniquely by Italian/bilingual name and region."""
        await self.ensure_loaded()
        norm_name = normalize_text(name)
        if not norm_name or not regione.strip():
            return None

        candidates = self._lookup_name_candidates(norm_name)
        matches = [c for c in candidates if _regions_match(c.regione, regione)]
        if len(matches) == 1:
            return matches[0]
        return None

    async def resolve_municipality(
        self,
        comune: str,
        provincia: str | None = None,
    ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate], list[str]]:
        """Resolve a municipality query by name, ISTAT code, or cadastral code."""
        caveats = await self.ensure_loaded()
        raw = comune.strip()
        if not raw:
            return None, [], caveats

        # 1. Numeric 4-6 ASCII digit ISTAT code
        if is_ascii_digits(raw) and 4 <= len(raw) <= 6:
            ref = self._by_istat.get(normalize_istat_code(raw))
            return ref, [], caveats

        # 2. 4-character Italian cadastral code (e.g. F205)
        if _CADASTRAL_RE.fullmatch(raw):
            ref = self._by_catastale.get(raw.upper())
            return ref, [], caveats

        # 3. Exact normalized Italian name with bilingual, compact, and alias fallbacks
        norm_name = normalize_text(raw)
        candidates = self._lookup_name_candidates(norm_name)
        if not candidates:
            caveats.append(
                f"Municipality '{raw}' was not found in ISTAT anagrafica. "
                "If this is a frazione or locality, pass the parent administrative comune name."
            )
            return None, [], caveats

        if provincia is not None and provincia.strip():
            prov_raw = provincia.strip()
            filtered = _filter_by_provincia(candidates, prov_raw, caveats)

            if not filtered:
                caveats.append(f"No municipality named '{raw}' matched provincia '{prov_raw}'.")
                return None, [], caveats
            if len(filtered) == 1:
                return filtered[0], [], caveats
            return None, [_to_candidate(c) for c in filtered], caveats

        if len(candidates) == 1:
            return candidates[0], [], caveats

        # Never silently pick one homonym
        return None, [_to_candidate(c) for c in candidates], caveats


__all__ = [
    "ISTAT_CACHE_KEY",
    "ISTAT_TTL_SECONDS",
    "ISTAT_XLSX_URL",
    "MAX_XLSX_MEMBERS",
    "MAX_XLSX_UNCOMPRESSED_BYTES",
    "IstatRepository",
    "ZipBombError",
    "validate_xlsx_zip_bytes",
]
