"""Unit tests for Italian address, municipality, and civic normalization."""

import pytest

from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    CivicKey,
    normalize_civico,
    normalize_dug_prefix,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
    street_body_tokens,
    street_match_score,
    token_overlap_score,
)


class TestTextAndDugNormalization:
    def test_strip_accents_and_lowercase(self) -> None:
        assert normalize_text("Forlì-Cesena") == "forli cesena"
        assert normalize_text("Città Sant’Angelo") == "citta sant angelo"
        assert normalize_text("L'Aquila") == "l aquila"
        assert normalize_text("L’Aquila") == "l aquila"
        assert normalize_text("   Reggio   nell'Emilia  ") == "reggio nell emilia"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("v. Roma", "via roma"),
            ("V. Torino", "via torino"),
            ("v.le Certosa", "viale certosa"),
            ("Vle. Monza", "viale monza"),
            ("p.za Duomo", "piazza duomo"),
            ("p.zza del Duomo", "piazza del duomo"),
            ("Pzza Navona", "piazza navona"),
            ("c.so Buenos Aires", "corso buenos aires"),
            ("Cso Italia", "corso italia"),
            ("l.go Cairoli", "largo cairoli"),
            ("s.s. 16 Adriatica", "strada statale 16 adriatica"),
            ("SS 16 Adriatica", "strada statale 16 adriatica"),
            ("loc. San Giuseppe", "localita san giuseppe"),
            ("Località San Giuseppe", "localita san giuseppe"),
        ],
    )
    def test_dug_prefix_normalization(self, raw: str, expected: str) -> None:
        assert normalize_dug_prefix(raw) == expected
        assert normalize_street(raw) == expected

    def test_token_overlap_score(self) -> None:
        assert token_overlap_score("Via Torino", "v. torino", street_mode=True) == 1.0
        assert token_overlap_score("Via Roma", "Via Roma Nord", street_mode=True) == pytest.approx(
            2 / 3
        )
        assert token_overlap_score("Via Roma", "Corso Italia", street_mode=True) == 0.0
        assert token_overlap_score("", "Via Roma") == 0.0

    def test_street_body_tokens_strips_dug_and_stop_particles(self) -> None:
        assert street_body_tokens("Via San Marco") == frozenset({"marco"})
        assert street_body_tokens("Via del Corso") == frozenset({"corso"})
        assert street_body_tokens("Strada Statale 16 Adriatica") == frozenset({"16", "adriatica"})
        assert street_body_tokens("Circonvallazione Gianicolense") == frozenset({"gianicolense"})
        assert street_body_tokens("Fondamenta dei Vetrai") == frozenset({"vetrai"})
        # Fallback to full body tokens when street consists solely of stop-words
        assert street_body_tokens("Via San") == frozenset({"san"})
        assert street_body_tokens("Via Monte") == frozenset({"monte"})

    def test_street_match_score_rejects_false_positives_and_accepts_true_matches(self) -> None:
        # CR-4 negative regressions
        assert street_match_score("Strada Statale 16", "Strada Statale 18") == 0.0
        assert (
            street_match_score("Strada Statale 16 Adriatica", "Strada Statale 18 Adriatica")
            == 0.0
        )
        assert street_match_score("Via San Marco", "Via San Paolo") == 0.0
        assert street_match_score("Via del Corso", "Via del Campo") == 0.0
        assert street_match_score("Via Giacomo Matteotti", "Via Giacomo Leopardi") < 0.75
        assert street_match_score("Via Roma", "Via Milano") == 0.0

        # True positives
        assert street_match_score("Via Torino", "v. torino") == 1.0
        assert street_match_score("Via Verdi", "Via Giuseppe Verdi") >= 0.75
        assert street_match_score("Corso Umberto I", "Corso Umberto") >= 0.75
        assert street_match_score("SS 16", "Strada Statale 16 Adriatica") >= 0.75
        assert street_match_score("Via del Corso", "VIA DEL CORSO") == 1.0


class TestIstatAndSardegna:
    def test_normalize_istat_code(self) -> None:
        assert normalize_istat_code("15146") == "015146"
        assert normalize_istat_code(15146) == "015146"
        assert normalize_istat_code("015146") == "015146"
        assert normalize_istat_code(" 113017 ") == "113017"
        assert normalize_istat_code("90047") == "090047"

    @pytest.mark.parametrize("bad", ["", "   ", "abc", "1234567", "-15146"])
    def test_normalize_istat_code_rejects_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_istat_code(bad)

    def test_sardegna_prov_sigle_contains_historic_and_2026(self) -> None:
        assert isinstance(SARDEGNA_PROV_SIGLE, frozenset)
        assert set(SARDEGNA_PROV_SIGLE) == {"CA", "CI", "NU", "OG", "OR", "OT", "SS", "SU", "VS"}


class TestCivicKeyNormalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2", CivicKey("2", "", "")),
            ("02", CivicKey("2", "", "")),
            ("2/A", CivicKey("2", "A", "")),
            ("2A", CivicKey("2", "A", "")),
            ("2 A", CivicKey("2", "A", "")),
            ("2-a", CivicKey("2", "A", "")),
            ("2 bis", CivicKey("2", "BIS", "")),
            ("2/bis", CivicKey("2", "BIS", "")),
            ("2BIS", CivicKey("2", "BIS", "")),
            ("10/1", CivicKey("10", "1", "")),
            ("snc", CivicKey("SNC", "", "")),
            ("S.N.C.", CivicKey("SNC", "", "")),
            ("10 rosso", CivicKey("10", "", "R")),
            ("10r", CivicKey("10", "", "R")),
            ("10 R", CivicKey("10", "", "R")),
            ("10/R", CivicKey("10", "", "R")),
            ("10 nero", CivicKey("10", "", "N")),
            ("10n", CivicKey("10", "", "N")),
            ("10 N", CivicKey("10", "", "N")),
            ("10/N", CivicKey("10", "", "N")),
            ("n. 10/A", CivicKey("10", "A", "")),
            ("10/A rosso", CivicKey("10", "A", "R")),
            ("10 int. 3", CivicKey("10", "", "")),
        ],
    )
    def test_normalize_civico_canonical(self, raw: str, expected: CivicKey) -> None:
        key = normalize_civico(raw)
        assert key == expected
        assert key == (expected.base_number, expected.exponent, expected.color)

    def test_red_black_never_match_plain_or_each_other(self) -> None:
        plain = normalize_civico("10")
        red = normalize_civico("10 rosso")
        red_short = normalize_civico("10/R")
        black = normalize_civico("10 nero")
        black_short = normalize_civico("10n")

        assert red == red_short == ("10", "", "R")
        assert black == black_short == ("10", "", "N")
        assert red != plain
        assert black != plain
        assert red != black

    def test_numbers_never_substring_match(self) -> None:
        assert normalize_civico("1") != normalize_civico("10")
        assert normalize_civico("1") != normalize_civico("11")
        assert normalize_civico("2") != normalize_civico("2/A")

    @pytest.mark.parametrize("bad", ["", "   ", "abc", "/A"])
    def test_normalize_civico_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_civico(bad)


class TestParseAddressAndCivico:
    def test_explicit_civico_not_resplit(self) -> None:
        parsed = parse_address_and_civico("Via 20 Settembre", civico="14/A")
        assert parsed.street == "Via 20 Settembre"
        assert parsed.civico == "14/A"
        assert parsed.civic_key == CivicKey("14", "A", "")
        assert parsed.unit_info is None

    def test_strips_internal_unit_qualifiers_before_splitting(self) -> None:
        parsed = parse_address_and_civico("Via Roma 10 int. 3")
        assert parsed.street == "Via Roma"
        assert parsed.civico == "10"
        assert parsed.civic_key == CivicKey("10", "", "")
        assert parsed.unit_info is not None
        assert "int. 3" in parsed.unit_info.lower()

    def test_strips_multiple_unit_qualifiers(self) -> None:
        parsed = parse_address_and_civico("Via Torino 2/A, scala B, piano 4, interno 12")
        assert parsed.street == "Via Torino"
        assert parsed.civico == "2/A"
        assert parsed.civic_key == CivicKey("2", "A", "")
        assert parsed.unit_info is not None
        assert "scala b" in parsed.unit_info.lower()
        assert "interno 12" in parsed.unit_info.lower()

    def test_strips_unit_qualifiers_from_explicit_civico(self) -> None:
        parsed = parse_address_and_civico("Via Roma", civico="10 scala A int. 2")
        assert parsed.street == "Via Roma"
        assert parsed.civico == "10"
        assert parsed.civic_key == CivicKey("10", "", "")
        assert parsed.unit_info is not None

    def test_does_not_split_numbered_street_without_civico(self) -> None:
        parsed = parse_address_and_civico("Via 20 Settembre")
        assert parsed.street == "Via 20 Settembre"
        assert parsed.civico is None
        assert parsed.civic_key is None

    def test_splits_numbered_street_with_trailing_civico(self) -> None:
        parsed = parse_address_and_civico("Via 20 Settembre 14")
        assert parsed.street == "Via 20 Settembre"
        assert parsed.civico == "14"
        assert parsed.civic_key == CivicKey("14", "", "")

    def test_splits_comma_separated_civico(self) -> None:
        parsed = parse_address_and_civico("Via 20 Settembre, 14")
        assert parsed.street == "Via 20 Settembre"
        assert parsed.civico == "14"
        assert parsed.civic_key == CivicKey("14", "", "")

    def test_splits_red_and_bis_and_snc_inline(self) -> None:
        p_red = parse_address_and_civico("Via Balbi 10 rosso")
        assert p_red.street == "Via Balbi"
        assert p_red.civic_key == CivicKey("10", "", "R")

        p_bis = parse_address_and_civico("Via Garibaldi 2 bis")
        assert p_bis.street == "Via Garibaldi"
        assert p_bis.civic_key == CivicKey("2", "BIS", "")

        p_snc = parse_address_and_civico("Via Campagna snc")
        assert p_snc.street == "Via Campagna"
        assert p_snc.civic_key == CivicKey("SNC", "", "")

    def test_does_not_strip_street_named_scala_or_piano(self) -> None:
        p1 = parse_address_and_civico("Via Scala 10")
        assert p1.street == "Via Scala"
        assert p1.civic_key == CivicKey("10", "", "")

        p2 = parse_address_and_civico("Via del Piano 5")
        assert p2.street == "Via del Piano"
        assert p2.civic_key == CivicKey("5", "", "")

    @pytest.mark.parametrize(
        ("raw", "expected_street", "expected_civico", "expected_unit"),
        [
            ("Via Scala 10 int. 2", "Via Scala", "10", "int. 2"),
            ("Via del Piano 5 int. 3", "Via del Piano", "5", "int. 3"),
            ("Via Palazzina 10 int. 2", "Via Palazzina", "10", "int. 2"),
        ],
    )
    def test_strips_trailing_unit_when_street_ends_with_unit_keyword(
        self,
        raw: str,
        expected_street: str,
        expected_civico: str,
        expected_unit: str,
    ) -> None:
        parsed = parse_address_and_civico(raw)
        assert parsed.street == expected_street
        assert parsed.civico == expected_civico
        assert parsed.civic_key == CivicKey(expected_civico, "", "")
        assert parsed.unit_info == expected_unit

    def test_does_not_split_highway_only_number(self) -> None:
        parsed = parse_address_and_civico("Strada Statale 16")
        assert parsed.street == "Strada Statale 16"
        assert parsed.civico is None
        assert parsed.civic_key is None

    @pytest.mark.parametrize(
        "street_name",
        [
            "Via Palermo",
            "Via Palestro",
            "Via Palladio",
            "Via Scarlatti",
            "Via Sciesa",
            "Via Scipione",
            "Via Edison",
            "Via Edolo",
            "Via Intelvi",
            "Via Palazzina Nuova",
        ],
    )
    def test_does_not_corrupt_italian_streets_starting_with_unit_substrings(
        self, street_name: str
    ) -> None:
        # Separate civico argument must preserve the full street name verbatim
        sep = parse_address_and_civico(street_name, civico="10")
        assert sep.street == street_name
        assert sep.civico == "10"
        assert sep.civic_key == CivicKey("10", "", "")
        assert sep.unit_info is None

        # Inline trailing civico must preserve the full street name
        inline = parse_address_and_civico(f"{street_name} 10")
        assert inline.street == street_name
        assert inline.civico == "10"
        assert inline.civic_key == CivicKey("10", "", "")
        assert inline.unit_info is None

        # Inline civico + explicit trailing unit qualifier must strip only unit qualifier
        with_unit = parse_address_and_civico(f"{street_name} 10 int. 3")
        assert with_unit.street == street_name
        assert with_unit.civico == "10"
        assert with_unit.civic_key == CivicKey("10", "", "")
        assert with_unit.unit_info is not None
        assert "int. 3" in with_unit.unit_info.lower()

        # Comma-separated unit qualifier in street + separate civico
        comma_unit = parse_address_and_civico(f"{street_name}, int. 3", civico="10")
        assert comma_unit.street == street_name
        assert comma_unit.civico == "10"
        assert comma_unit.civic_key == CivicKey("10", "", "")
        assert comma_unit.unit_info is not None
        assert "int. 3" in comma_unit.unit_info.lower()

    def test_strips_unit_from_explicit_civico_and_supports_floor_keywords(self) -> None:
        parsed = parse_address_and_civico("Via Palermo", civico="10 int. 3")
        assert parsed.street == "Via Palermo"
        assert parsed.civico == "10"
        assert parsed.civic_key == CivicKey("10", "", "")
        assert parsed.unit_info == "int. 3"

        p_terra = parse_address_and_civico("Via Roma 5 piano terra")
        assert p_terra.street == "Via Roma"
        assert p_terra.civico == "5"
        assert p_terra.civic_key == CivicKey("5", "", "")
        assert p_terra.unit_info is not None
        assert "piano terra" in p_terra.unit_info.lower()

        p_rosso = parse_address_and_civico("Via Balbi 10 rosso int. 2")
        assert p_rosso.street == "Via Balbi"
        assert p_rosso.civic_key == CivicKey("10", "", "R")
        assert p_rosso.unit_info == "int. 2"
