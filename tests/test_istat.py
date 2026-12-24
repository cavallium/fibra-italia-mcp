"""Unit tests for the ISTAT municipality repository adapter."""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

import httpx
import openpyxl
import pytest
import respx
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont

from fibra_italia_mcp.cache import DiskCache
from fibra_italia_mcp.sources import create_stateless_client
from fibra_italia_mcp.sources.istat import (
    ISTAT_XLSX_URL,
    MAX_XLSX_MEMBERS,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    IstatRepository,
    ZipBombError,
    validate_xlsx_zip_bytes,
)
from tests.conftest import age_file

ISTAT_HEADERS = [
    "Codice Regione",
    "Codice dell'Unità territoriale sovracomunale (valida a fini statistici)",
    "Codice Provincia (Storico)(1)",
    "Progressivo del Comune (2)",
    "Codice Comune formato alfanumerico",
    "Denominazione (Italiana e straniera)",
    "Denominazione in italiano",
    "Denominazione altra lingua",
    "Codice Ripartizione Geografica",
    "Ripartizione geografica",
    "Denominazione Regione",
    "Denominazione dell'Unità territoriale sovracomunale\n(valida a fini statistici)",
    "Tipologia di Unità territoriale sovracomunale",
    "Flag Comune capoluogo di provincia/città metropolitana/libero consorzio",
    "Sigla automobilistica",
    "Codice Comune formato numerico",
    "Codice Catastale del comune",
]


def _build_istat_xlsx(
    rows: list[list[object]],
    *,
    headers: list[str] | None = None,
    rich_text_cells: dict[tuple[int, int], CellRichText] | None = None,
) -> bytes:
    """Create a realistic synthetic ISTAT Elenco-comuni-italiani.xlsx in memory."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(headers if headers is not None else ISTAT_HEADERS)
    for row in rows:
        ws.append(row)
    if rich_text_cells:
        for (r_idx, c_idx), rt_val in rich_text_cells.items():
            ws.cell(row=r_idx, column=c_idx, value=rt_val)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _sample_rows() -> list[list[object]]:
    return [
        # Milano (numeric int code -> zfill(6) -> "015146")
        [
            3,
            215,
            15,
            146,
            15146,
            "Milano",
            "Milano",
            None,
            1,
            "Nord-ovest",
            "Lombardia",
            "Milano",
            3,
            1,
            "MI",
            15146,
            "F205",
        ],
        # Torino (4-digit unpadded code -> "001272")
        [
            "01",
            "201",
            "001",
            "272",
            "1272",
            "Torino",
            "Torino",
            None,
            1,
            "Nord-ovest",
            "Piemonte",
            "Torino",
            3,
            1,
            "TO",
            1272,
            "L219",
        ],
        # Castro (BG) - homonym 1
        [
            "03",
            "016",
            "016",
            "065",
            "016065",
            "Castro",
            "Castro",
            None,
            1,
            "Nord-ovest",
            "Lombardia",
            "Bergamo",
            1,
            0,
            "BG",
            16065,
            "C337",
        ],
        # Castro (LE) - homonym 2
        [
            "16",
            "075",
            "075",
            "096",
            "075096",
            "Castro",
            "Castro",
            None,
            4,
            "Sud",
            "Puglia",
            "Lecce",
            1,
            0,
            "LE",
            75096,
            "M261",
        ],
        # Bolzano/Bozen - bilingual
        [
            "04",
            "021",
            "021",
            "008",
            "021008",
            "Bolzano/Bozen",
            "Bolzano",
            "Bozen",
            2,
            "Nord-est",
            "Trentino-Alto Adige/Südtirol",
            "Bolzano/Bozen",
            2,
            1,
            "BZ",
            21008,
            "A952",
        ],
        # Olbia - 2026 Sardegna province code 113 (OT)
        [
            "20",
            "113",
            "113",
            "017",
            "113017",
            "Olbia",
            "Olbia",
            None,
            5,
            "Isole",
            "Sardegna",
            "Gallura Nord-Est Sardegna",
            1,
            1,
            "OT",
            113017,
            "G015",
        ],
        # Empty / blank row that should be skipped gracefully
        [None] * 17,
    ]


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_zip_bomb_rejects_excessive_uncompressed_size() -> None:
    # Highly compressible zeroes exceed 25 MB uncompressed while staying tiny compressed
    oversized = b"\x00" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1024)
    payload = _make_zip_bytes({"xl/worksheets/sheet1.xml": oversized})
    assert len(payload) < 512 * 1024  # tiny compressed zip bomb

    with pytest.raises(ZipBombError, match="uncompressed"):
        validate_xlsx_zip_bytes(payload)


def test_zip_bomb_rejects_excessive_member_count() -> None:
    entries = {f"xl/entry_{i}.xml": b"<a/>" for i in range(MAX_XLSX_MEMBERS + 1)}
    payload = _make_zip_bytes(entries)

    with pytest.raises(ZipBombError, match="member"):
        validate_xlsx_zip_bytes(payload)


async def test_istat_repository_rejects_zip_bomb_during_load(tmp_path: Path) -> None:
    oversized = b"\x00" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1024)
    bomb_bytes = _make_zip_bytes({"xl/worksheets/sheet1.xml": oversized})

    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=bomb_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))
            with pytest.raises(ZipBombError):
                await repo.resolve_municipality("Milano")


async def test_istat_loads_xlsx_with_empty_cells_rich_text_and_zfill6(tmp_path: Path) -> None:
    rich_milano = CellRichText(
        TextBlock(InlineFont(b=True), "Mil"),
        TextBlock(InlineFont(i=True), "ano"),
    )
    xlsx_bytes = _build_istat_xlsx(
        _sample_rows(),
        rich_text_cells={(2, 7): rich_milano},  # Row 2, Col 7 = "Denominazione in italiano"
    )

    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            milano, cands, caveats = await repo.resolve_municipality("Milano")
            assert milano is not None
            assert cands == []
            assert caveats == []
            assert milano.codice_istat == "015146"
            assert milano.pro_com_unpadded == "15146"
            assert milano.sigla_provincia == "MI"
            assert milano.codice_catastale == "F205"
            assert milano.codice_regione == "03"

            # 4-digit ISTAT code zero-padded to 6 digits
            torino, cands_to, _ = await repo.resolve_municipality("1272")
            assert torino is not None
            assert cands_to == []
            assert torino.codice_istat == "001272"
            assert torino.comune == "Torino"

            # 5-digit ISTAT lookup
            milano_5, _, _ = await repo.resolve_municipality("15146")
            assert milano_5 is not None
            assert milano_5.codice_istat == "015146"

            # 4-char cadastral lookup (case-insensitive)
            olbia_cat, _, _ = await repo.resolve_municipality("g015")
            assert olbia_cat is not None
            assert olbia_cat.codice_istat == "113017"
            assert olbia_cat.sigla_provincia == "OT"


async def test_istat_homonym_disambiguation_and_provincia_filter(tmp_path: Path) -> None:
    xlsx_bytes = _build_istat_xlsx(_sample_rows())
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            # Ambiguous homonym must never silently pick one
            ref, cands, _ = await repo.resolve_municipality("Castro")
            assert ref is None
            assert len(cands) == 2
            sigle = {c.sigla_provincia for c in cands}
            assert sigle == {"BG", "LE"}

            # Disambiguated by 2-letter sigla
            bg_ref, bg_cands, _ = await repo.resolve_municipality("Castro", provincia="BG")
            assert bg_ref is not None
            assert bg_cands == []
            assert bg_ref.codice_istat == "016065"

            # Disambiguated by full province name
            le_ref, le_cands, _ = await repo.resolve_municipality("Castro", provincia="Lecce")
            assert le_ref is not None
            assert le_cands == []
            assert le_ref.codice_istat == "075096"


async def test_istat_bilingual_fallback_and_sardegna_sigla_fallback(tmp_path: Path) -> None:
    xlsx_bytes = _build_istat_xlsx(_sample_rows())
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            # Bilingual full name fallback
            bz, _, _ = await repo.resolve_municipality("Bolzano/Bozen")
            assert bz is not None
            assert bz.codice_istat == "021008"

            # 2026 Sardegna municipality queried with pre-2026 sigla "SS"
            olbia, cands, caveats = await repo.resolve_municipality("Olbia", provincia="SS")
            assert olbia is not None
            assert cands == []
            assert olbia.codice_istat == "113017"
            assert olbia.sigla_provincia == "OT"
            assert any("Sardegna" in c for c in caveats)

            # Wrong non-Sardegna provincia must NOT match via Sardegna fallback
            wrong, _, _ = await repo.resolve_municipality("Olbia", provincia="MI")
            assert wrong is None

            # Reverse helper by name + region
            by_reg = await repo.resolve_by_name_and_region("Olbia", "Sardegna")
            assert by_reg is not None
            assert by_reg.codice_istat == "113017"


async def test_istat_missing_required_headers_raises_value_error(tmp_path: Path) -> None:
    bad_xlsx = _build_istat_xlsx(
        [["015146", "Milano"]],
        headers=["Codice Comune formato alfanumerico", "Denominazione in italiano"],
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=bad_xlsx))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))
            with pytest.raises(ValueError, match="Missing required ISTAT"):
                await repo.resolve_municipality("Milano")


async def test_istat_frazione_not_found_returns_caveat_and_stale_if_error(tmp_path: Path) -> None:
    xlsx_bytes = _build_istat_xlsx(_sample_rows())
    cache = DiskCache(tmp_path)
    path = cache.put("istat_elenco_comuni.xlsx", xlsx_bytes)
    # Age cache entry beyond 7d TTL to trigger stale-if-error
    age_file(path, 8 * 24 * 3600)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(503))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cache)
            ref, cands, caveats = await repo.resolve_municipality("Mestre")
            assert ref is None
            assert cands == []
            assert any("stale" in c.lower() for c in caveats)
            assert any("frazione" in c.lower() for c in caveats)


def _spoof_zip_file_size(zip_bytes: bytes, declared_size: int) -> bytes:
    """Patch local file header and central directory uncompressed_size fields."""
    patched = bytearray(zip_bytes)
    size_le = struct.pack("<I", declared_size)

    # Patch Local File Header (PK\x03\x04): uncompressed_size at offset +22..+26
    lfh_idx = patched.find(b"PK\x03\x04")
    assert lfh_idx != -1
    patched[lfh_idx + 22 : lfh_idx + 26] = size_le

    # Patch Central Directory Header (PK\x01\x02): uncompressed_size at offset +24..+28
    cdh_idx = patched.find(b"PK\x01\x02")
    assert cdh_idx != -1
    patched[cdh_idx + 24 : cdh_idx + 28] = size_le

    return bytes(patched)


def test_zip_bomb_rejects_spoofed_central_directory_file_size() -> None:
    """CR-8: streaming validation rejects ZIP archives with spoofed file_size headers."""
    limit = 256 * 1024  # 256 KB
    oversized = b"\x00" * (limit * 4)  # 1 MB actual uncompressed payload
    raw_zip = _make_zip_bytes({"xl/worksheets/sheet1.xml": oversized})
    spoofed_zip = _spoof_zip_file_size(raw_zip, declared_size=16)

    # Sanity check: central directory claims only 16 bytes
    with zipfile.ZipFile(io.BytesIO(spoofed_zip)) as zf:
        assert zf.infolist()[0].file_size == 16

    # Python 3.13+ ZipExtFile truncates at declared file_size and raises BadZipFile (ValueError);
    # older Python 3.10-3.12 streams past declared file_size and trips ZipBombError directly.
    with pytest.raises((ZipBombError, ValueError)):
        validate_xlsx_zip_bytes(spoofed_zip, max_uncompressed_bytes=limit)


def test_zip_bomb_streaming_guard_raises_zip_bomb_error_when_stream_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-8: streaming 64 KB chunk counter raises ZipBombError when member exceeds limit."""
    limit = 128 * 1024  # 128 KB
    oversized = b"\x00" * (limit * 4)  # 512 KB actual uncompressed payload
    raw_zip = _make_zip_bytes({"xl/worksheets/sheet1.xml": oversized})

    orig_infolist = zipfile.ZipFile.infolist
    orig_open = zipfile.ZipFile.open
    real_sizes: dict[str, int] = {}

    def _spoofed_infolist(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        infos = orig_infolist(self)
        for info in infos:
            real_sizes[info.filename] = info.file_size
            info.file_size = 16  # spoof central directory header below limit
        return infos

    def _unbounded_open(
        self: zipfile.ZipFile,
        name: str | zipfile.ZipInfo,
        mode: str = "r",
        pwd: bytes | None = None,
    ) -> object:
        if isinstance(name, zipfile.ZipInfo) and name.filename in real_sizes:
            name.file_size = real_sizes[name.filename]
        return orig_open(self, name, mode=mode, pwd=pwd)

    monkeypatch.setattr(zipfile.ZipFile, "infolist", _spoofed_infolist)
    monkeypatch.setattr(zipfile.ZipFile, "open", _unbounded_open)

    with pytest.raises(ZipBombError, match="actual decompressed size"):
        validate_xlsx_zip_bytes(raw_zip, max_uncompressed_bytes=limit)


async def test_istat_invalid_payload_does_not_poison_cache_and_uses_stale_if_error(
    tmp_path: Path,
) -> None:
    """CR-2: corrupt/HTML/zip-bomb responses must not overwrite disk cache & use stale fallback."""
    valid_xlsx = _build_istat_xlsx(_sample_rows())
    cache = DiskCache(tmp_path)
    path = cache.put("istat_elenco_comuni.xlsx", valid_xlsx)
    age_file(path, 8 * 24 * 3600)

    oversized = b"\x00" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1024)
    bomb_bytes = _make_zip_bytes({"xl/worksheets/sheet1.xml": oversized})

    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(
            side_effect=[
                httpx.Response(200, content=b"<html>502 Bad Gateway</html>"),
                httpx.Response(200, content=bomb_bytes),
            ]
        )
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cache)
            ref1, _, caveats1 = await repo.resolve_municipality("Milano")
            assert ref1 is not None
            assert ref1.codice_istat == "015146"
            assert any("stale" in c.lower() for c in caveats1)
            # Disk cache must still hold the original valid XLSX bytes
            assert path.read_bytes() == valid_xlsx

            ref2, _, caveats2 = await repo.resolve_municipality("Torino")
            assert ref2 is not None
            assert ref2.codice_istat == "001272"
            assert any("stale" in c.lower() for c in caveats2)
            assert path.read_bytes() == valid_xlsx

    # Cold cache must not persist corrupt response
    cold_cache = DiskCache(tmp_path / "cold")
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(
            return_value=httpx.Response(200, content=b"<html>error</html>")
        )
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cold_cache)
            with pytest.raises(ValueError, match="Invalid ISTAT XLSX"):
                await repo.resolve_municipality("Milano")
    assert cold_cache.get("istat_elenco_comuni.xlsx", 3600) is None


async def test_istat_bilingual_provincia_matching(tmp_path: Path) -> None:
    """R2B-5: bilingual province names match either Italian or foreign segment."""
    rows = [
        *_sample_rows(),
        [
            "02",
            "007",
            "007",
            "003",
            "007003",
            "Aosta/Aoste",
            "Aosta",
            "Aoste",
            1,
            "Nord-ovest",
            "Valle d'Aosta/Vallée d'Aoste",
            "Valle d'Aosta/Vallée d'Aoste",
            1,
            1,
            "AO",
            7003,
            "A326",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            bz_it, _, _ = await repo.resolve_municipality("Bolzano", provincia="Bolzano")
            assert bz_it is not None
            assert bz_it.codice_istat == "021008"

            bz_de, _, _ = await repo.resolve_municipality("Bolzano", provincia="Bozen")
            assert bz_de is not None
            assert bz_de.codice_istat == "021008"

            ao_it, _, _ = await repo.resolve_municipality("Aosta", provincia="Valle d'Aosta")
            assert ao_it is not None
            assert ao_it.codice_istat == "007003"

            ao_fr, _, _ = await repo.resolve_municipality("Aosta", provincia="Vallée d'Aoste")
            assert ao_fr is not None
            assert ao_fr.codice_istat == "007003"


async def test_istat_sardegna_caveat_gated_and_non_ascii_digits_rejected(tmp_path: Path) -> None:
    """R2B-16: Sardegna matched-sigla caveat only when len(filtered)==1; reject non-ASCII digits."""
    rows = [
        *_sample_rows(),
        # Two synthetic Sardegna homonyms under different 2026 sigle
        [
            "20",
            "113",
            "113",
            "099",
            "113099",
            "San Giovanni",
            "San Giovanni",
            None,
            5,
            "Isole",
            "Sardegna",
            "Gallura Nord-Est Sardegna",
            1,
            0,
            "OT",
            113099,
            "Z001",
        ],
        [
            "20",
            "119",
            "119",
            "099",
            "119099",
            "San Giovanni",
            "San Giovanni",
            None,
            5,
            "Isole",
            "Sardegna",
            "Sulcis Iglesiente",
            1,
            0,
            "CI",
            119099,
            "Z002",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            ref, cands, caveats = await repo.resolve_municipality("San Giovanni", provincia="SS")
            assert ref is None
            assert len(cands) == 2
            assert not any("Matched provincia" in c for c in caveats)

            # Non-ASCII digits must NOT be treated as an ISTAT code
            fullwidth_code = "\uff10\uff11\uff15\uff11\uff14\uff16"
            fullwidth_ref, _, _ = await repo.resolve_municipality(fullwidth_code)
            assert fullwidth_ref is None
            superscript_ref, _, _ = await repo.resolve_municipality("\u00b9\u00b2\u00b3\u00b4")
            assert superscript_ref is None


async def test_istat_cold_fetch_parses_once_and_warm_calls_skip_disk_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2B-12: cold fetch parses XLSX once; warm calls skip DiskCache.get until disk changes."""
    from fibra_italia_mcp.sources import istat as istat_mod

    xlsx_bytes = _build_istat_xlsx(_sample_rows())
    parse_calls = 0
    orig_parse = istat_mod._parse_istat_xlsx

    def _counting_parse(data: bytes, *, validate: bool = True) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(data, validate=validate)

    monkeypatch.setattr(istat_mod, "_parse_istat_xlsx", _counting_parse)

    cache = DiskCache(tmp_path)
    disk_get_calls = 0
    orig_get = cache.get

    def _counting_get(key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        nonlocal disk_get_calls
        disk_get_calls += 1
        return orig_get(key, ttl_seconds)

    monkeypatch.setattr(cache, "get", _counting_get)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cache)
            ref1, _, _ = await repo.resolve_municipality("Milano")
            assert ref1 is not None
            assert parse_calls == 1

            disk_reads_after_cold = disk_get_calls
            ref2, _, _ = await repo.resolve_municipality("Torino")
            ref3, _, _ = await repo.resolve_municipality("Olbia")
            assert ref2 is not None
            assert ref3 is not None
            # Warm calls must skip reading the multi-MB disk file and skip re-parsing
            assert disk_get_calls == disk_reads_after_cold
            assert parse_calls == 1

            # Replacing the file on disk (different size/mtime) triggers clean reload
            updated_rows = [*_sample_rows()]
            updated_rows.append(
                [
                    "12",
                    "058",
                    "058",
                    "091",
                    "058091",
                    "Roma",
                    "Roma",
                    None,
                    3,
                    "Centro",
                    "Lazio",
                    "Roma",
                    3,
                    1,
                    "RM",
                    58091,
                    "H501",
                ]
            )
            cache.put("istat_elenco_comuni.xlsx", _build_istat_xlsx(updated_rows))
            roma, _, _ = await repo.resolve_municipality("Roma")
            assert roma is not None
            assert roma.codice_istat == "058091"
            assert parse_calls == 2


async def test_r3d3_istat_everyday_city_aliases_spacing_and_disambiguation(tmp_path: Path) -> None:
    """R3D-3: compact & preposition-stripped fallback resolves everyday Italian city names."""
    rows = [
        *_sample_rows(),
        [
            "07",
            "008",
            "008",
            "055",
            "008055",
            "Sanremo",
            "Sanremo",
            None,
            1,
            "Nord-ovest",
            "Liguria",
            "Imperia",
            1,
            0,
            "IM",
            8055,
            "I138",
        ],
        [
            "08",
            "035",
            "035",
            "033",
            "035033",
            "Reggio nell'Emilia",
            "Reggio nell'Emilia",
            None,
            2,
            "Nord-est",
            "Emilia-Romagna",
            "Reggio nell'Emilia",
            1,
            1,
            "RE",
            35033,
            "H223",
        ],
        [
            "18",
            "080",
            "080",
            "063",
            "080063",
            "Reggio di Calabria",
            "Reggio di Calabria",
            None,
            4,
            "Sud",
            "Calabria",
            "Reggio Calabria",
            3,
            1,
            "RC",
            80063,
            "H224",
        ],
        [
            "15",
            "065",
            "065",
            "037",
            "065037",
            "Cava de' Tirreni",
            "Cava de' Tirreni",
            None,
            4,
            "Sud",
            "Campania",
            "Salerno",
            1,
            0,
            "SA",
            65037,
            "C361",
        ],
        # Two synthetic comuni colliding under preposition stripping -> must disambiguate!
        [
            "05",
            "025",
            "025",
            "051",
            "025051",
            "San Vito di Cadore",
            "San Vito di Cadore",
            None,
            2,
            "Nord-est",
            "Veneto",
            "Belluno",
            1,
            0,
            "BL",
            25051,
            "I392",
        ],
        [
            "05",
            "026",
            "026",
            "099",
            "026099",
            "San Vito del Cadore",
            "San Vito del Cadore",
            None,
            2,
            "Nord-est",
            "Veneto",
            "Treviso",
            1,
            0,
            "TV",
            26099,
            "Z991",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            sanremo, cands, _ = await repo.resolve_municipality("San Remo")
            assert sanremo is not None
            assert cands == []
            assert sanremo.codice_istat == "008055"

            re_ref, cands, _ = await repo.resolve_municipality("Reggio Emilia")
            assert re_ref is not None
            assert cands == []
            assert re_ref.codice_istat == "035033"

            rc_ref, cands, _ = await repo.resolve_municipality("Reggio Calabria")
            assert rc_ref is not None
            assert cands == []
            assert rc_ref.codice_istat == "080063"

            cava_ref, cands, _ = await repo.resolve_municipality("Cava dei Tirreni")
            assert cava_ref is not None
            assert cands == []
            assert cava_ref.codice_istat == "065037"

            # Exact match still wins over preposition-stripped sibling
            exact_sv, cands, _ = await repo.resolve_municipality("San Vito di Cadore")
            assert exact_sv is not None
            assert cands == []
            assert exact_sv.codice_istat == "025051"

            # Ambiguous preposition-stripped fallback must return candidates, never guess
            ambig_ref, ambig_cands, _ = await repo.resolve_municipality("San Vito Cadore")
            assert ambig_ref is None
            assert len(ambig_cands) == 2
            assert {c.codice_istat for c in ambig_cands} == {"025051", "026099"}

            # Disambiguated with provincia
            bl_ref, bl_cands, _ = await repo.resolve_municipality("San Vito Cadore", provincia="BL")
            assert bl_ref is not None
            assert bl_cands == []
            assert bl_ref.codice_istat == "025051"


async def test_r3b8_r3b11_istat_no_pending_memory_pin_and_canonical_region_match(
    tmp_path: Path,
) -> None:
    """R3B-8 & R3B-11: no _pending_parsed pin on unchanged refresh; canonical region aliases."""
    rows = [
        *_sample_rows(),
        [
            "02",
            "007",
            "007",
            "003",
            "007003",
            "Aosta/Aoste",
            "Aosta",
            "Aoste",
            1,
            "Nord-ovest",
            "Valle d'Aosta/Vallée d'Aoste",
            "Valle d'Aosta/Vallée d'Aoste",
            1,
            1,
            "AO",
            7003,
            "A326",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    cache = DiskCache(tmp_path)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cache)
            aosta = await repo.resolve_by_name_and_region("Aosta", "Val d'Aosta")
            assert aosta is not None
            assert aosta.codice_istat == "007003"
            assert not hasattr(repo, "_pending_parsed")

            # Age cache beyond TTL and return identical bytes -> must not pin parsed data
            path = cache._resolve_key_path("istat_elenco_comuni.xlsx")
            age_file(path, 8 * 24 * 3600)
            bz = await repo.resolve_by_name_and_region("Bolzano", "Trentino-Alto Adige")
            assert bz is not None
            assert bz.codice_istat == "021008"
            assert not hasattr(repo, "_pending_parsed")


async def test_r3cr2_istat_regions_match_pa_bolzano_and_pa_trento_with_taa(
    tmp_path: Path,
) -> None:
    """R3-CR2: P.A. Bolzano and P.A. Trento match Trentino-Alto Adige, never each other."""
    from fibra_italia_mcp.sources.istat import _regions_match

    assert _regions_match("Trentino-Alto Adige/Südtirol", "P.A. Bolzano") is True
    assert _regions_match("P.A. di Bolzano", "Trentino-Alto Adige") is True
    assert _regions_match("Alto Adige", "Trentino-Alto Adige/Südtirol") is True
    assert _regions_match("Trentino-Alto Adige/Südtirol", "P.A. Trento") is True
    assert _regions_match("P.A. di Trento", "Trentino-Alto Adige") is True
    assert _regions_match("Trentino", "Trentino-Alto Adige/Südtirol") is True
    assert _regions_match("P.A. Bolzano", "P.A. Trento") is False
    assert _regions_match("P.A. Bolzano", "Lombardia") is False

    rows = [
        *_sample_rows(),
        [
            "04",
            "022",
            "022",
            "205",
            "022205",
            "Trento",
            "Trento",
            None,
            2,
            "Nord-est",
            "Trentino-Alto Adige/Südtirol",
            "Trento",
            2,
            1,
            "TN",
            22205,
            "L378",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))

            bz = await repo.resolve_by_name_and_region("Bolzano", "P.A. Bolzano")
            assert bz is not None
            assert bz.codice_istat == "021008"

            tn = await repo.resolve_by_name_and_region("Trento", "P.A. Trento")
            assert tn is not None
            assert tn.codice_istat == "022205"


async def test_r4b10_r4b8_istat_pa_sigla_enforcement_and_cached_dataset_loader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4B-10 & R4B-8: P.A. Bolzano/Trento require BZ/TN sigla; loader avoids stale re-parse."""
    from fibra_italia_mcp.cache import CachedDatasetLoader
    from fibra_italia_mcp.sources import istat as istat_mod

    rows = [
        *_sample_rows(),
        [
            "04",
            "022",
            "022",
            "205",
            "022205",
            "Trento",
            "Trento",
            None,
            2,
            "Nord-est",
            "Trentino-Alto Adige/Südtirol",
            "Trento",
            2,
            1,
            "TN",
            22205,
            "L378",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    parse_calls = 0
    orig_parse = istat_mod._parse_istat_xlsx

    def _counting_parse(data: bytes, *, validate: bool = True) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(data, validate=validate)

    monkeypatch.setattr(istat_mod, "_parse_istat_xlsx", _counting_parse)

    cache = DiskCache(tmp_path)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(
            side_effect=[
                httpx.Response(200, content=xlsx_bytes),
                httpx.Response(503),
                httpx.Response(503),
            ]
        )
        async with create_stateless_client() as client:
            repo = IstatRepository(client, cache)
            assert isinstance(repo._loader, CachedDatasetLoader)

            # R4B-10: Cross-PA mismatches MUST return None
            assert await repo.resolve_by_name_and_region("Trento", "P.A. Bolzano") is None
            assert await repo.resolve_by_name_and_region("Bolzano", "P.A. Trento") is None
            # Matching PA returns exact municipality
            bz = await repo.resolve_by_name_and_region("Bolzano", "P.A. Bolzano")
            assert bz is not None
            assert bz.codice_istat == "021008"
            tn = await repo.resolve_by_name_and_region("Trento", "P.A. Trento")
            assert tn is not None
            assert tn.codice_istat == "022205"

            # R4B-8: Stale outage retries reuse digest-cached index without re-parsing
            path = cache._resolve_key_path("istat_elenco_comuni.xlsx")
            age_file(path, 8 * 24 * 3600)
            m1, _, cav1 = await repo.resolve_municipality("Milano")
            m2, _, cav2 = await repo.resolve_municipality("Torino")
            assert m1 is not None
            assert m2 is not None
            assert any("stale" in c.lower() for c in cav1)
            assert any("stale" in c.lower() for c in cav2)
            assert parse_calls == 1


async def test_r5b10_r5c4_r5d8_istat_tier_fallthrough_bilingual_slash_and_cleanup(
    tmp_path: Path,
) -> None:
    """R5B-10, R5C-4, R5D-8: '/'-split bilingual, tier fallthrough, region boundaries, cleanup."""
    from fibra_italia_mcp.sources.istat import _regions_match

    # R5B-10: word-boundary prefix guard in _regions_match
    assert _regions_match("Emilia-Romagna", "Emilia") is True
    assert _regions_match("Friuli-Venezia Giulia", "Friuli") is True
    assert _regions_match("Lombardia", "Lom") is False
    assert _regions_match("Abruzzo", "A") is False
    assert _regions_match("Molise", "Mo") is False

    # R5D-8: unused get_by_istat removed
    assert not hasattr(IstatRepository, "get_by_istat")

    rows = [
        *_sample_rows(),
        # Exact by_name="San Vito di Cadore" (BL, Veneto) + alias-tier sibling in TV & Lombardia
        [
            "05",
            "025",
            "025",
            "051",
            "025051",
            "San Vito di Cadore",
            "San Vito di Cadore",
            None,
            2,
            "Nord-est",
            "Veneto",
            "Belluno",
            1,
            0,
            "BL",
            25051,
            "I392",
        ],
        [
            "03",
            "015",
            "015",
            "099",
            "015099",
            "San Vito del Cadore",
            "San Vito del Cadore",
            None,
            1,
            "Nord-ovest",
            "Lombardia",
            "Milano",
            1,
            0,
            "MI",
            15099,
            "Z992",
        ],
        # Compact-tier sibling: "Sanremo" (IM, Liguria) vs exact "San Remo" (TO, Piemonte)
        [
            "07",
            "008",
            "008",
            "055",
            "008055",
            "Sanremo",
            "Sanremo",
            None,
            1,
            "Nord-ovest",
            "Liguria",
            "Imperia",
            1,
            0,
            "IM",
            8055,
            "I138",
        ],
        [
            "01",
            "001",
            "001",
            "999",
            "001999",
            "San Remo",
            "San Remo",
            None,
            1,
            "Nord-ovest",
            "Piemonte",
            "Torino",
            1,
            0,
            "TO",
            1999,
            "Z993",
        ],
    ]
    xlsx_bytes = _build_istat_xlsx(rows)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(ISTAT_XLSX_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes))
        async with create_stateless_client() as client:
            repo = IstatRepository(client, DiskCache(tmp_path))
            # R5C-4: unused self._cache removed
            assert not hasattr(repo, "_cache")

            # R5B-10: reversed '/'-split bilingual input "Bozen/Bolzano"
            bz_rev, bz_cands, _ = await repo.resolve_municipality("Bozen/Bolzano")
            assert bz_rev is not None
            assert bz_cands == []
            assert bz_rev.codice_istat == "021008"

            bz_rev_prov, _, _ = await repo.resolve_municipality("Bozen/Bolzano", provincia="BZ")
            assert bz_rev_prov is not None
            assert bz_rev_prov.codice_istat == "021008"

            bz_rev_reg = await repo.resolve_by_name_and_region("Bozen/Bolzano", "P.A. Bolzano")
            assert bz_rev_reg is not None
            assert bz_rev_reg.codice_istat == "021008"

            # R5B-10: tier fallthrough when provincia eliminates by_name candidate
            sr_im, _, _ = await repo.resolve_municipality("San Remo", provincia="IM")
            assert sr_im is not None
            assert sr_im.codice_istat == "008055"

            sv_mi, _, _ = await repo.resolve_municipality("San Vito di Cadore", provincia="MI")
            assert sv_mi is not None
            assert sv_mi.codice_istat == "015099"

            # R5B-10: tier fallthrough when regione eliminates by_name candidate
            sr_lig = await repo.resolve_by_name_and_region("San Remo", "Liguria")
            assert sr_lig is not None
            assert sr_lig.codice_istat == "008055"

            sv_lom = await repo.resolve_by_name_and_region("San Vito di Cadore", "Lombardia")
            assert sv_lom is not None
            assert sv_lom.codice_istat == "015099"
