"""ISTAT Italian municipality anagrafica (.xlsx) repository adapter."""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import openpyxl  # type: ignore[import-untyped]

from fibra_italia_mcp.cache import CachedDatasetLoader, DiskCache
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


def _find_istat_header_map(row_iter: Iterator[tuple[Any, ...]]) -> dict[str, int]:
    """Scan the first 5 worksheet rows to locate all required ISTAT header columns."""
    best_map: dict[str, int] = {}
    for _ in range(5):
        candidate_row = next(row_iter, None)
        if candidate_row is None:
            break
        mapped = _map_header_row(candidate_row)
        if len(mapped) > len(best_map):
            best_map = mapped
        if _REQUIRED_COLUMNS.issubset(mapped):
            return mapped

    missing = sorted(_REQUIRED_COLUMNS - set(best_map))
    raise ValueError(f"Missing required ISTAT XLSX columns: {missing}")


def _parse_istat_row(
    raw_row: tuple[Any, ...],
    col_map: dict[str, int],
    max_idx: int,
    bilingual_idx: int | None,
) -> tuple[MunicipalityRef, str] | None:
    """Parse one ISTAT worksheet row into (MunicipalityRef, bilingual_raw) or None."""
    if not raw_row:
        return None
    row = (
        tuple(raw_row) + (None,) * (max_idx + 1 - len(raw_row))
        if len(raw_row) <= max_idx
        else raw_row
    )

    raw_istat = _cell_to_str(row[col_map["codice_istat"]])
    comune = _cell_to_str(row[col_map["comune"]])
    if not raw_istat or not comune:
        return None

    try:
        codice_istat = normalize_istat_code(raw_istat)
    except ValueError:
        return None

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
    bilingual_raw = _cell_to_str(row[bilingual_idx]) if bilingual_idx is not None else ""
    return ref, bilingual_raw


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
        col_map = _find_istat_header_map(row_iter)
        bilingual_idx = col_map.get("bilingual_name")
        max_idx = max(col_map.values())

        municipalities: list[MunicipalityRef] = []
        bilingual_entries: list[tuple[str, MunicipalityRef]] = []

        for raw_row in row_iter:
            parsed_row = _parse_istat_row(raw_row, col_map, max_idx, bilingual_idx)
            if parsed_row is None:
                continue
            ref, bilingual_raw = parsed_row
            municipalities.append(ref)
            if bilingual_raw:
                bilingual_entries.append((bilingual_raw, ref))

        if not municipalities:
            raise ValueError("ISTAT XLSX workbook contains no valid municipality rows")

        return municipalities, bilingual_entries
    finally:
        wb.close()


_TAA_PA_KEYS: frozenset[str] = frozenset({"pa bolzano", "pa trento"})
_PA_REQUIRED_SIGLA: dict[str, str] = {
    "pa bolzano": "BZ",
    "pa trento": "TN",
}


def _is_word_prefix(longer: str, shorter: str) -> bool:
    return longer.startswith(f"{shorter} ")


def _regions_match(a: str, b: str) -> bool:
    ca = canonicalize_region_name(a)
    cb = canonicalize_region_name(b)
    if not ca or not cb:
        return False
    if ca == cb or _is_word_prefix(ca, cb) or _is_word_prefix(cb, ca):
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


@dataclass(frozen=True, slots=True)
class _IstatIndex:
    by_istat: dict[str, MunicipalityRef]
    by_catastale: dict[str, MunicipalityRef]
    by_name: dict[str, list[MunicipalityRef]]
    by_bilingual: dict[str, list[MunicipalityRef]]
    by_compact: dict[str, list[MunicipalityRef]]
    by_alias: dict[str, list[MunicipalityRef]]


_EMPTY_ISTAT_INDEX = _IstatIndex(
    by_istat={},
    by_catastale={},
    by_name={},
    by_bilingual={},
    by_compact={},
    by_alias={},
)


def _build_istat_index(data: bytes) -> _IstatIndex:
    """Validate, parse, and index an ISTAT XLSX payload atomically."""
    municipalities, bilingual_entries = _parse_istat_xlsx(data, validate=True)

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

    return _IstatIndex(
        by_istat=by_istat,
        by_catastale=by_catastale,
        by_name=by_name,
        by_bilingual=by_bilingual,
        by_compact=by_compact,
        by_alias=by_alias,
    )


def _lookup_tier_for_keys(
    index_map: dict[str, list[MunicipalityRef]],
    keys: list[str],
) -> list[MunicipalityRef]:
    found: list[MunicipalityRef] = []
    for key in keys:
        if not key:
            continue
        for ref in index_map.get(key, ()):
            if ref not in found:
                found.append(ref)
    return found


def _name_key_groups(raw_name: str, norm_name: str) -> list[list[str]]:
    groups: list[list[str]] = [[norm_name]]
    if "/" not in raw_name:
        return groups
    split_keys: list[str] = []
    for seg in raw_name.split("/"):
        seg_norm = normalize_text(seg)
        if seg_norm and seg_norm != norm_name and seg_norm not in split_keys:
            split_keys.append(seg_norm)
    if split_keys:
        groups.append(split_keys)
    return groups


class IstatRepository:
    """Loads, caches, indexes, and resolves Italian municipalities from ISTAT XLSX."""

    def __init__(self, client: httpx.AsyncClient, cache: DiskCache) -> None:
        self._client = client
        self._loader: CachedDatasetLoader[_IstatIndex] = CachedDatasetLoader(
            cache=cache,
            key=ISTAT_CACHE_KEY,
            ttl_seconds=ISTAT_TTL_SECONDS,
            parser=_build_istat_index,
        )
        self._index: _IstatIndex = _EMPTY_ISTAT_INDEX

    async def _fetch_raw_xlsx(self) -> bytes:
        return await fetch_bytes_limited(
            self._client,
            "GET",
            ISTAT_XLSX_URL,
            max_bytes=MAX_HTTP_BYTES,
        )

    async def ensure_loaded(self) -> list[str]:
        """Ensure the ISTAT index is loaded and return any staleness caveats."""
        index, is_stale, stale_age = await self._loader.load(self._fetch_raw_xlsx)
        self._index = index
        if is_stale:
            return [f"ISTAT municipality dataset served from stale cache (age: {int(stale_age)}s)."]
        return []

    def _iter_name_candidate_tiers(self, raw_name: str) -> Iterator[list[MunicipalityRef]]:
        """Yield candidates in priority order across tiers and '/'-split bilingual segments."""
        norm_name = normalize_text(raw_name)
        if not norm_name:
            return
        index = self._index
        tier_specs = (
            (index.by_name, lambda k: k),
            (index.by_bilingual, lambda k: k),
            (index.by_compact, lambda k: k.replace(" ", "")),
            (index.by_alias, _strip_city_prepositions),
        )
        for keys in _name_key_groups(raw_name, norm_name):
            for tier_map, transform in tier_specs:
                candidates = _lookup_tier_for_keys(tier_map, [transform(k) for k in keys])
                if candidates:
                    yield candidates

    async def resolve_by_name_and_region(
        self,
        name: str,
        regione: str,
    ) -> MunicipalityRef | None:
        """Resolve a municipality uniquely by Italian/bilingual name and region."""
        await self.ensure_loaded()
        raw = name.strip()
        if not normalize_text(raw) or not regione.strip():
            return None

        required_sigla = _PA_REQUIRED_SIGLA.get(canonicalize_region_name(regione))
        for candidates in self._iter_name_candidate_tiers(raw):
            matches = [
                c
                for c in candidates
                if _regions_match(c.regione, regione)
                and (required_sigla is None or c.sigla_provincia.upper() == required_sigla)
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                return None
        return None

    def _resolve_by_name_with_provincia(
        self,
        raw: str,
        prov_raw: str,
        caveats: list[str],
    ) -> tuple[MunicipalityRef | None, list[DisambiguationCandidate]]:
        had_any = False
        for candidates in self._iter_name_candidate_tiers(raw):
            had_any = True
            tier_caveats: list[str] = []
            filtered = _filter_by_provincia(candidates, prov_raw, tier_caveats)
            if not filtered:
                continue
            caveats.extend(tier_caveats)
            if len(filtered) == 1:
                return filtered[0], []
            return None, [_to_candidate(c) for c in filtered]

        if had_any:
            caveats.append(f"No municipality named '{raw}' matched provincia '{prov_raw}'.")
        else:
            caveats.append(
                f"Municipality '{raw}' was not found in ISTAT anagrafica. "
                "If this is a frazione or locality, pass the parent administrative comune name."
            )
        return None, []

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
            ref = self._index.by_istat.get(normalize_istat_code(raw))
            return ref, [], caveats

        # 2. 4-character Italian cadastral code (e.g. F205)
        if _CADASTRAL_RE.fullmatch(raw):
            ref = self._index.by_catastale.get(raw.upper())
            return ref, [], caveats

        # 3. Normalized Italian name with bilingual, compact, alias, and '/'-split fallbacks
        if provincia is not None and provincia.strip():
            ref, cands = self._resolve_by_name_with_provincia(raw, provincia.strip(), caveats)
            return ref, cands, caveats

        candidates = next(self._iter_name_candidate_tiers(raw), [])
        if not candidates:
            caveats.append(
                f"Municipality '{raw}' was not found in ISTAT anagrafica. "
                "If this is a frazione or locality, pass the parent administrative comune name."
            )
            return None, [], caveats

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
