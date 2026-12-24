"""Unit tests for Italian address, municipality, and civic normalization."""

import time

import pytest

from fibra_italia_mcp.models import MunicipalityRef
from fibra_italia_mcp.normalization import (
    SARDEGNA_PROV_SIGLE,
    SARDEGNA_PROVINCE_NAMES,
    CivicKey,
    bilingual_name_variants,
    canonicalize_region_name,
    canonicalize_wholesaler,
    decode_csv_bytes,
    extract_dug_and_body,
    generate_street_query_variants,
    is_ascii_digits,
    normalize_civico,
    normalize_csv_headers,
    normalize_dug_prefix,
    normalize_iso_date,
    normalize_istat_code,
    normalize_street,
    normalize_text,
    parse_address_and_civico,
    parse_italian_float,
    parse_italian_int,
    split_multi_region_text,
    street_body_tokens,
    street_match_score,
)


class TestTextAndDugNormalization:
    def test_strip_accents_and_lowercase(self) -> None:
        assert normalize_text("Forlì-Cesena") == "forli cesena"
        assert normalize_text("Città Sant\u2019Angelo") == "citta sant angelo"
        assert normalize_text("L'Aquila") == "l aquila"
        assert normalize_text("L\u2019Aquila") == "l aquila"
        assert normalize_text("   Reggio   nell'Emilia  ") == "reggio nell emilia"
        assert normalize_text("Via 1º Maggio") == "via 1 maggio"
        assert normalize_text("Via 1° Maggio") == "via 1 maggio"
        assert normalize_text("Via 1ª Traversa") == "via 1 traversa"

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

    def test_extract_dug_and_body(self) -> None:
        assert extract_dug_and_body("v. Roma") == ("via", "roma")
        assert extract_dug_and_body("P.zza del Duomo") == ("piazza", "del duomo")
        assert extract_dug_and_body("SS 16 Adriatica") == ("strada statale", "16 adriatica")
        assert extract_dug_and_body("Garibaldi") == ("", "garibaldi")
        assert extract_dug_and_body("Via") == ("via", "")
        assert extract_dug_and_body("   ") == ("", "")

    def test_generate_street_query_variants(self) -> None:
        calzaiuoli = generate_street_query_variants("Via dei Calzaiuoli")
        assert calzaiuoli[0] == "via dei calzaiuoli"
        assert "via calzaiuoli" in calzaiuoli
        assert "calzaiuoli" in calzaiuoli
        assert len(calzaiuoli) <= 4
        assert len(calzaiuoli) == len(set(calzaiuoli))

        venti = generate_street_query_variants("Via 20 Settembre")
        assert venti[0] == "via 20 settembre"
        assert "via xx settembre" in venti
        assert "20 settembre" in venti
        assert len(venti) <= 4

        ventesimo = generate_street_query_variants("Via XX Settembre")
        assert ventesimo[0] == "via xx settembre"
        assert "via 20 settembre" in ventesimo
        assert len(ventesimo) <= 4

        primo = generate_street_query_variants("v. 1º Maggio")
        assert primo[0] == "via 1 maggio"
        assert "via i maggio" in primo
        assert len(primo) <= 4

        assert generate_street_query_variants("") == []

    def test_street_body_tokens_strips_dug_and_stop_particles(self) -> None:
        assert street_body_tokens("Via San Marco") == frozenset({"san", "marco"})
        assert street_body_tokens("Via Monte Rosa") == frozenset({"monte", "rosa"})
        assert street_body_tokens("Via del Corso") == frozenset({"corso"})
        assert street_body_tokens("Via dei Calzaiuoli") == frozenset({"calzaiuoli"})
        assert street_body_tokens("Strada Statale 16 Adriatica") == frozenset({"16", "adriatica"})
        assert street_body_tokens("Circonvallazione Gianicolense") == frozenset({"gianicolense"})
        assert street_body_tokens("Fondamenta dei Vetrai") == frozenset({"vetrai"})
        # Fallback to full body tokens when street consists solely of stop-words
        assert street_body_tokens("Via dei") == frozenset({"dei"})

    def test_street_match_score_rejects_false_positives_and_accepts_true_matches(self) -> None:
        # Conflicting DUGs must NEVER match (R2A-2 / R2B-2)
        assert street_match_score("Via Roma", "Piazza Roma") == 0.0
        assert street_match_score("Via Roma", "Viale Roma") == 0.0
        assert street_match_score("Via Roma", "Corso Roma") == 0.0
        assert street_match_score("Via Roma", "Piazza Roma Antica") == 0.0

        # Non-stripped distinctive tokens (san/monte/ponte/don) prevent false subset matches
        assert street_match_score("Via San Giuseppe", "Via Giuseppe Verdi") < 0.75
        assert street_match_score("Via Monte Rosa", "Via Rosa Luxemburg") < 0.75
        assert street_match_score("Via San Marco", "Via San Paolo") < 0.75

        # Numeric mismatches & unrelated streets
        assert street_match_score("Strada Statale 16", "Strada Statale 18") == 0.0
        assert (
            street_match_score("Strada Statale 16 Adriatica", "Strada Statale 18 Adriatica") == 0.0
        )
        assert street_match_score("Corso Umberto I", "Corso Umberto II") == 0.0
        assert street_match_score("Via del Corso", "Via del Campo") == 0.0
        assert street_match_score("Via Giacomo Matteotti", "Via Giacomo Leopardi") < 0.75
        assert street_match_score("Via Roma", "Via Milano") == 0.0
        assert street_match_score("Via Torino", "Via Torinotto") == 0.0

        # Roman <-> Arabic & ordinal true positives (R2A-8)
        assert street_match_score("Via XX Settembre", "Via 20 Settembre") == 1.0
        assert street_match_score("Via IV Novembre", "Via 4 Novembre") == 1.0
        assert street_match_score("Via XXV Aprile", "Via 25 Aprile") == 1.0
        assert street_match_score("Via 1º Maggio", "Via 1° Maggio") == 1.0
        assert street_match_score("Via I Maggio", "Via 1° Maggio") == 1.0
        assert street_match_score("Via dei Calzaiuoli", "Via Calzaiuoli") == 1.0

        # Standard true positives
        assert street_match_score("Via Torino", "v. torino") == 1.0
        assert street_match_score("Via Garibaldi", "Via Giuseppe Garibaldi") >= 0.75
        assert street_match_score("Via Verdi", "Via Giuseppe Verdi") >= 0.75
        assert street_match_score("Via Mazzini", "Via Giuseppe Mazzini") >= 0.75
        assert street_match_score("Corso Umberto I", "Corso Umberto") >= 0.75
        assert street_match_score("SS 16", "Strada Statale 16 Adriatica") >= 0.75
        assert street_match_score("Via del Corso", "VIA DEL CORSO") == 1.0

    @pytest.mark.parametrize(
        ("requested", "candidate"),
        [
            ("Via Milano", "Via Giovanni da Milano"),
            ("Via Roma", "Via Roma Libera"),
            ("Via Roma", "Via Nuova Roma"),
            ("Via Roma", "Via Roma Vecchia"),
            ("Via Roma", "Via Roma Nord"),
            ("Via Roma", "Via Porta Roma"),
            ("Via Marco", "Via San Marco"),
            ("Via Trento", "Via Trento e Trieste"),
            ("Via San Giovanni", "Via San Giovanni Bosco"),
            ("Via Santa Maria", "Via Santa Maria delle Grazie"),
            ("Via Roma", "Via Martiri di Roma"),
        ],
    )
    def test_street_match_score_rejects_subset_false_positives(
        self, requested: str, candidate: str
    ) -> None:
        """R3D-1 & R3A-4: strict subsets with qualifiers/prepositions/suffixes stay <0.55."""
        assert street_match_score(requested, candidate) < 0.55
        assert street_match_score(candidate, requested) < 0.55

    def test_contextual_article_i_vs_roman_one(self) -> None:
        """R3A-5: 'i' article is stripped (not '1'); Roman 'I' before month or regal name -> '1'."""
        assert street_match_score("Via tra i Monti", "Via tra Monti") == 1.0
        assert street_match_score("Via sotto i Portici", "Via sotto Portici") == 1.0
        assert street_body_tokens("Via tra i Monti") == frozenset({"tra", "monti"})

        tra_variants = generate_street_query_variants("Via tra i Monti")
        assert "via tra 1 monti" not in tra_variants
        assert "tra 1 monti" not in tra_variants
        assert "via tra monti" in tra_variants

        maggio_variants = generate_street_query_variants("Via I Maggio")
        assert "via 1 maggio" in maggio_variants
        assert "via maggio" not in maggio_variants
        assert "maggio" not in maggio_variants

        assert street_match_score("Via I Maggio", "Via 1 Maggio") == 1.0
        assert street_match_score("Corso Umberto I", "Corso Umberto 1") == 1.0

    @pytest.mark.parametrize(
        ("spelled", "numeric_or_roman"),
        [
            ("Via Venti Settembre", "Via XX Settembre"),
            ("Via Venti Settembre", "Via 20 Settembre"),
            ("Via Quattro Novembre", "Via IV Novembre"),
            ("Via Quattro Novembre", "Via 4 Novembre"),
            ("Via Venticinque Aprile", "Via XXV Aprile"),
            ("Via Venticinque Aprile", "Via 25 Aprile"),
            ("Via Primo Maggio", "Via I Maggio"),
            ("Via Primo Maggio", "Via 1 Maggio"),
            ("Via Due Giugno", "Via 2 Giugno"),
            ("Via Ventiquattro Maggio", "Via XXIV Maggio"),
        ],
    )
    def test_spelled_out_italian_date_street_numbers(
        self, spelled: str, numeric_or_roman: str
    ) -> None:
        """R3A-6: spelled-out Italian date street numbers match Roman and Arabic forms."""
        assert street_match_score(spelled, numeric_or_roman) == 1.0
        assert street_match_score(numeric_or_roman, spelled) == 1.0
        # Ensure 'Primo Levi' (surname, not date) is NOT converted to '1 levi'
        assert street_body_tokens("Via Primo Levi") == frozenset({"primo", "levi"})

    @pytest.mark.parametrize(
        ("spelled", "expected_arabic", "expected_roman"),
        [
            ("Via Venti Settembre", "via 20 settembre", "via xx settembre"),
            ("Via Quattro Novembre", "via 4 novembre", "via iv novembre"),
            ("Via Venticinque Aprile", "via 25 aprile", "via xxv aprile"),
            ("Via Primo Maggio", "via 1 maggio", "via i maggio"),
        ],
    )
    def test_r3cr1_spelled_date_query_variants_emit_both_arabic_and_roman(
        self,
        spelled: str,
        expected_arabic: str,
        expected_roman: str,
    ) -> None:
        """R3-CR1: spelled-out Italian date streets emit BOTH Arabic and Roman variants (<= 4)."""
        variants = generate_street_query_variants(spelled)
        assert len(variants) <= 4
        assert len(variants) == len(set(variants))
        assert expected_arabic in variants
        assert expected_roman in variants

        # Non-date 'Primo Levi' must not emit Arabic or Roman date swaps
        levi_variants = generate_street_query_variants("Via Primo Levi")
        assert "via 1 levi" not in levi_variants
        assert "via i levi" not in levi_variants

    def test_venetian_regional_dugs_and_sr_sc_abbreviations(self) -> None:
        """R3A-7: Venetian/regional DUGs and s.r./sr/s.c./sc abbreviations."""
        assert normalize_dug_prefix("SR 11") == "strada regionale 11"
        assert normalize_dug_prefix("S.R. 11 Padana") == "strada regionale 11 padana"
        assert normalize_dug_prefix("SC 5") == "strada comunale 5"
        assert normalize_dug_prefix("S.C. 5") == "strada comunale 5"

        assert extract_dug_and_body("Sestiere San Marco") == ("sestiere", "san marco")
        assert extract_dug_and_body("Campiello dei Miracoli") == ("campiello", "dei miracoli")
        assert extract_dug_and_body("Salizada San Lio") == ("salizada", "san lio")
        assert extract_dug_and_body("Sottoportico dei Preti") == ("sottoportico", "dei preti")
        assert extract_dug_and_body("Corte Contarina") == ("corte", "contarina")
        assert extract_dug_and_body("Riviera del Brenta") == ("riviera", "del brenta")
        assert extract_dug_and_body("Rio Terà San Leonardo") == ("rio tera", "san leonardo")

        assert street_match_score("Sestiere San Marco", "Campo San Marco") == 0.0
        assert street_match_score("Sestiere San Marco", "Via San Marco") == 0.0
        assert "dorsoduro" in generate_street_query_variants("Sestiere Dorsoduro")

        # SR 11 / SC 5 must NOT be split into civico="11" / "5"
        p_sr = parse_address_and_civico("SR 11")
        assert p_sr.street == "SR 11"
        assert p_sr.civico is None
        p_sc = parse_address_and_civico("S.C. 5")
        assert p_sc.street == "S.C. 5"
        assert p_sc.civico is None
        # SR 11 42 splits trailing civico cleanly
        p_sr_civ = parse_address_and_civico("SR 11 42")
        assert p_sr_civ.street == "SR 11"
        assert p_sr_civ.civico == "42"

    def test_r4a4_single_letter_roman_initial_vs_date_and_regal(self) -> None:
        """R4A-4/R4D-4: single-letter V/X keeps initials intact while converting dates/regal."""
        assert street_body_tokens("Via V. Emanuele") == frozenset({"v", "emanuele"})
        assert street_body_tokens("Via V. Veneto") == frozenset({"v", "veneto"})
        assert street_body_tokens("Via V. Alfieri") == frozenset({"v", "alfieri"})

        emanuele_variants = generate_street_query_variants("Via V. Emanuele")
        assert "via 5 emanuele" not in emanuele_variants
        assert "5 emanuele" not in emanuele_variants

        veneto_variants = generate_street_query_variants("Via V. Veneto")
        assert "via 5 veneto" not in veneto_variants

        # Dates and trailing regal positions still convert V -> 5 and X -> 10
        assert street_match_score("Via V Maggio", "Via 5 Maggio") == 1.0
        assert street_match_score("Via X Marzo", "Via 10 Marzo") == 1.0
        assert street_match_score("Via Carlo V", "Via Carlo 5") == 1.0
        assert street_match_score("Via Pio X", "Via Pio 10") == 1.0
        assert street_match_score("Via Leone X", "Via Leone 10") == 1.0

    @pytest.mark.parametrize(
        ("requested", "candidate", "min_score"),
        [
            ("Via F.lli Rosselli", "Via Fratelli Rosselli", 1.0),
            ("Via F. lli Cervi", "Via Fratelli Cervi", 1.0),
            ("Via Flli Bandiera", "Via Fratelli Bandiera", 1.0),
            ("Via S. Marco", "Via San Marco", 0.85),
            ("Via S. Lucia", "Via Santa Lucia", 0.85),
            ("Via S. Stefano", "Via Santo Stefano", 0.85),
            ("Via SS. Apostoli", "Via Santi Apostoli", 0.85),
            ("Piazza SS. Annunziata", "Piazza della Santissima Annunziata", 0.85),
            ("Via G. Garibaldi", "Via Giuseppe Garibaldi", 0.85),
            ("Via V. Emanuele", "Via Vittorio Emanuele", 0.85),
            ("Corso V. Emanuele II", "Corso Vittorio Emanuele II", 0.85),
            ("Via C. Colombo", "Via Cristoforo Colombo", 0.85),
            ("Via L. Da Vinci", "Via Leonardo Da Vinci", 0.85),
            ("Via M. Polo", "Via Marco Polo", 0.85),
            ("Via Da Vinci", "Via Leonardo Da Vinci", 0.80),
            ("Via Di Vittorio", "Via Giuseppe Di Vittorio", 0.80),
            ("Via Della Robbia", "Via Luca Della Robbia", 0.80),
        ],
    )
    def test_r4a4_abbreviations_initials_and_patronymic_surnames_match(
        self, requested: str, candidate: str, min_score: float
    ) -> None:
        """R4A-4 / R4D-4: Italian street abbreviations, given-name initials, and patronymics."""
        assert street_match_score(requested, candidate) >= min_score
        assert street_match_score(candidate, requested) >= min_score

    @pytest.mark.parametrize(
        ("requested", "candidate"),
        [
            ("Via M. Garibaldi", "Via Giuseppe Garibaldi"),
            ("Via S. Marco", "Via San Paolo"),
            ("Piazza G. Garibaldi", "Via Giuseppe Garibaldi"),
            ("Via Milano", "Via Giovanni da Milano"),
            ("Via Roma", "Via Martiri di Roma"),
            ("Via M. Rosa", "Via Monte Rosa"),
        ],
    )
    def test_r4a4_wrong_initials_and_non_patronymic_subsets_still_rejected(
        self, requested: str, candidate: str
    ) -> None:
        assert street_match_score(requested, candidate) < 0.55
        assert street_match_score(candidate, requested) < 0.55

    def test_r5a1_r5d1_stopword_initials_preserved_and_contradicting_rejected(self) -> None:
        """R5A-1 / R5D-1: leading initials A./D./I./L. are preserved; contradicting pairs <0.55."""
        # Contradicting initials against full given name
        for init in ("A", "D", "I", "L"):
            score_ab = street_match_score(f"Via {init}. Garibaldi", "Via Giuseppe Garibaldi")
            score_ba = street_match_score("Via Giuseppe Garibaldi", f"Via {init}. Garibaldi")
            assert score_ab == score_ba
            assert score_ab < 0.55, f"Via {init}. Garibaldi falsely matched Giuseppe: {score_ab}"

        # All contradicting (X, Y) pairs across A..Z must score < 0.55 and be symmetric
        letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        for i, x in enumerate(letters):
            for y in letters[i + 1 :]:
                s1 = street_match_score(f"Via {x}. Garibaldi", f"Via {y}. Garibaldi")
                s2 = street_match_score(f"Via {y}. Garibaldi", f"Via {x}. Garibaldi")
                assert s1 == s2
                assert s1 < 0.55, f"Via {x}. vs Via {y}. Garibaldi = {s1}"

        # Diaz contradicting cases
        assert street_match_score("Via A. Diaz", "Via Giovanni Diaz") < 0.55
        assert street_match_score("Via Giovanni Diaz", "Via A. Diaz") < 0.55
        assert street_match_score("Via A. Diaz", "Via G. Diaz") < 0.55
        assert street_match_score("Via G. Diaz", "Via A. Diaz") < 0.55

        # Valid initial matches (including patronymic and regal)
        valid_pairs = [
            ("Via A. Diaz", "Via Armando Diaz", 0.85),
            ("Via D. Alighieri", "Via Dante Alighieri", 0.85),
            ("Via D. Manin", "Via Daniele Manin", 0.85),
            ("Via L. Battisti", "Via Lucio Battisti", 0.85),
            ("Via L. Da Vinci", "Via Leonardo Da Vinci", 0.85),
            ("Via I. Nievo", "Via Ippolito Nievo", 0.85),
            ("Via L. Vinci", "Via Leonardo Da Vinci", 0.80),
            ("Via A. Emanuele", "Via Alberto Emanuele II", 0.80),
            ("Via G. A. Borgese", "Via Giuseppe Antonio Borgese", 0.85),
        ]
        for a, b, min_score in valid_pairs:
            s_ab = street_match_score(a, b)
            s_ba = street_match_score(b, a)
            assert s_ab == s_ba, f"Asymmetry for {a!r} vs {b!r}: {s_ab} != {s_ba}"
            assert s_ab >= min_score, f"{a!r} vs {b!r} scored {s_ab} < {min_score}"

        # Contradicting initial with regal numeral and second initial
        assert street_match_score("Via A. Emanuele", "Via Vittorio Emanuele II") < 0.55
        assert street_match_score("Via G. A. Borgese", "Via G. M. Borgese") < 0.55

        # Apostrophe elisions stay stopwords (D'Azeglio, dell'Orso, l'Aquila)
        assert street_match_score("Via D'Azeglio", "Via Massimo D'Azeglio") >= 0.80
        assert street_match_score("Via Massimo D'Azeglio", "Via D'Azeglio") >= 0.80
        assert street_match_score("Via d'Annunzio", "Via Gabriele d'Annunzio") >= 0.80
        assert street_match_score("Via dell'Orso", "Via dell Orso") == 1.0
        assert street_match_score("Via dell'Orso", "Via Orso") >= 0.80
        assert street_match_score("Via L'Aquila", "Via Aquila") == 1.0
        assert street_body_tokens("Via D'Azeglio") == frozenset({"azeglio"})
        assert street_body_tokens("Via L'Aquila") == frozenset({"aquila"})
        assert street_body_tokens("Via A. Garibaldi") == frozenset({"a", "garibaldi"})

    def test_r5a2_r5d3_r5d5_r5b9_ss_saints_highways_and_query_variants(self) -> None:
        """R5A-2 / R5D-3 / R5D-5 / R5B-9: SS saints, dotted S.S., Via S.S. 16, query variants."""
        # Non-numbered SS. must NEVER expand to 'strada statale'
        assert normalize_dug_prefix("SS. Apostoli") == "ss apostoli"
        assert normalize_dug_prefix("SS. Annunziata") == "ss annunziata"
        assert normalize_dug_prefix("SS. Trinità") == "ss trinita"
        assert normalize_dug_prefix("S.S. Trinità") == "ss trinita"
        assert normalize_dug_prefix("Via S.S. Trinità") == "via ss trinita"

        # Dotted S.S. matches SS. and Santissima >= 0.95
        assert street_match_score("Via S.S. Trinità", "Via SS. Trinità") == 1.0
        assert street_match_score("Via S.S. Trinità", "Via Santissima Trinità") >= 0.95
        assert street_match_score("Via Santissima Trinità", "Via S.S. Trinità") >= 0.95
        assert street_match_score("SS. Apostoli", "Santi Apostoli") >= 0.95

        # Via S.S. 16 / Via S.P. 25 highway normalization
        assert street_match_score("Via S.S. 16", "Strada Statale 16") == 1.0
        assert street_match_score("Via S.S. 16", "SS 16") == 1.0
        assert street_match_score("Via SS 16", "Strada Statale 16") == 1.0
        assert street_match_score("Via S.P. 25", "Strada Provinciale 25") == 1.0
        assert street_match_score("Via SP 25", "Strada Provinciale 25") == 1.0
        assert street_match_score("Via S.R. 11", "Strada Regionale 11") == 1.0
        assert street_match_score("Via S.C. 5", "Strada Comunale 5") == 1.0

        # Query variants for SS., S., and leading given-name initials
        apostoli = generate_street_query_variants("Piazza SS. Apostoli")
        assert len(apostoli) <= 5
        assert "piazza santi apostoli" in apostoli
        assert "piazza santissima apostoli" in apostoli
        assert "apostoli" in apostoli

        annunziata = generate_street_query_variants("Piazza SS. Annunziata")
        assert len(annunziata) <= 5
        assert "piazza santissima annunziata" in annunziata
        assert "piazza santi annunziata" in annunziata
        assert "annunziata" in annunziata

        san_marco = generate_street_query_variants("Via S. Marco")
        assert len(san_marco) <= 5
        assert "via san marco" in san_marco

        emanuele = generate_street_query_variants("Corso V. Emanuele II")
        assert len(emanuele) <= 4
        assert "corso emanuele ii" in emanuele

        garibaldi = generate_street_query_variants("Via G. Garibaldi")
        assert len(garibaldi) <= 4
        assert "via garibaldi" in garibaldi

    @pytest.mark.parametrize(
        ("requested", "candidate"),
        [
            ("Via Marco", "Via S. Marco"),
            ("Via Croce", "Via Santissima Croce"),
            ("Via Pietro", "Via Santissimo Pietro"),
            ("Via Apostoli", "Via Santissimi Apostoli"),
            ("Via Anime", "Via Santissime Anime"),
        ],
    )
    def test_r5a3_saint_subset_blocking_tokens(self, requested: str, candidate: str) -> None:
        """R5A-3: 's' and 'santissim*' block false subset matches while S.<->San stays 0.95."""
        assert street_match_score(requested, candidate) < 0.55
        assert street_match_score(candidate, requested) < 0.55
        assert street_match_score("Via S. Marco", "Via San Marco") == 0.95


class TestIstatDateAndSardegna:
    def test_is_ascii_digits(self) -> None:
        assert is_ascii_digits("015146") is True
        assert is_ascii_digits("0") is True
        assert is_ascii_digits("") is False
        assert is_ascii_digits("\u0660\u0661\u0665\u0661\u0664\u0666") is False
        assert is_ascii_digits("\uff11\uff15\uff11\uff14\uff16") is False
        assert is_ascii_digits("²") is False
        assert is_ascii_digits("12a") is False

    def test_normalize_istat_code(self) -> None:
        assert normalize_istat_code("15146") == "015146"
        assert normalize_istat_code(15146) == "015146"
        assert normalize_istat_code("015146") == "015146"
        assert normalize_istat_code(" 113017 ") == "113017"
        assert normalize_istat_code("90047") == "090047"

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "abc",
            "1234567",
            "-15146",
            "\u0660\u0661\u0665\u0661\u0664\u0666",
            "\uff11\uff15\uff11\uff14\uff16",
            "15²46",
        ],
    )
    def test_normalize_istat_code_rejects_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError, match="Invalid ISTAT municipality code"):
            normalize_istat_code(bad)

    @pytest.mark.parametrize("wrong_type", [None, 12.3, True, ["015146"]])
    def test_normalize_istat_code_rejects_wrong_type(self, wrong_type: object) -> None:
        with pytest.raises(TypeError, match="must be str or int"):
            normalize_istat_code(wrong_type)  # type: ignore[arg-type]

    def test_municipality_ref_rejects_non_ascii_istat(self) -> None:
        with pytest.raises(ValueError, match="Invalid ISTAT municipality code"):
            MunicipalityRef(
                codice_istat="٠١٥١٤٦",
                comune="Milano",
                provincia="Milano",
                sigla_provincia="MI",
                regione="Lombardia",
                codice_regione="03",
                codice_catastale="F205",
            )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2026-09-30", "2026-09-30"),
            ("2026-09-30T14:22:00Z", "2026-09-30"),
            ("05/10/2026", "2026-10-05"),
            ("18/06/2026", "2026-06-18"),
            ("6/18/26", "2026-06-18"),
            ("6/5/26", "2026-06-05"),
            ("6/18/2026", "2026-06-18"),
            ("05-10-2026", "2026-10-05"),
            ("Q3 2026", "Q3 2026"),
            ("31/02/2026", "31/02/2026"),
            ("", None),
            ("   ", None),
            ("-", None),
            ("--", None),
            (None, None),
        ],
    )
    def test_normalize_iso_date(self, raw: str | None, expected: str | None) -> None:
        assert normalize_iso_date(raw) == expected

    def test_normalize_iso_date_explicit_us_preference(self) -> None:
        assert normalize_iso_date("6/5/2026", prefer_day_first=False) == "2026-06-05"
        assert normalize_iso_date("6/5/2026", prefer_day_first=True) == "2026-05-06"

    @pytest.mark.parametrize(
        ("raw", "prefer_day_first", "expected"),
        [
            ("1/19/2024 12:00:00 AM", None, "2024-01-19"),
            ("10/21/2024 12:00:00 AM", None, "2024-10-21"),
            ("6/5/2024 12:00:00 AM", None, "2024-06-05"),
            ("6/5/2024 12:00:00 AM", False, "2024-06-05"),
            ("6/5/2024 12:00:00 AM", True, "2024-05-06"),
            ("05/10/2026 00:00:00", None, "2026-10-05"),
            ("05/10/2026 00:00:00", False, "2026-05-10"),
            ("2026/09/30", None, "2026-09-30"),
            ("2026/09/30 14:22:00", None, "2026-09-30"),
        ],
    )
    def test_normalize_iso_date_timestamps_and_slash_iso(
        self, raw: str, prefer_day_first: bool | None, expected: str
    ) -> None:
        """R3D-2 & R3A-10: support .NET AM/PM timestamps, HH:MM:SS, and YYYY/MM/DD."""
        assert normalize_iso_date(raw, prefer_day_first=prefer_day_first) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("N/A", None),
            ("n/a", None),
            ("null", None),
            ("NULL", None),
            ("none", None),
            ("None", None),
            ("\u2014", None),
            ("\u2013", None),
            ("2026-10-05 garbage", "2026-10-05 garbage"),
            ("2026-10-05T14:22:00+02:00", "2026-10-05"),
            ("2026-10-05T14:22:00.123Z", "2026-10-05"),
            ("15/03/99", "1999-03-15"),
            ("15/03/80", "1980-03-15"),
            ("15/03/79", "2079-03-15"),
            ("6/18/26", "2026-06-18"),
        ],
    )
    def test_r4a10_normalize_iso_date_placeholders_strict_suffix_and_pivot(
        self, raw: str, expected: str | None
    ) -> None:
        """R4A-10: dash/NA placeholders, strict ISO time/TZ suffix, and 2-digit year pivot."""
        assert normalize_iso_date(raw) == expected

    @pytest.mark.parametrize(
        "invalid_ts",
        [
            "2026-06-18T25:00:00Z",
            "2026-06-18T12:60:00Z",
            "2026-06-18T12:00:60Z",
            "2026-06-18T12:00:00+25:00",
            "2026-06-18T12:00:00-02:60",
            "18/06/2026 25:00:00",
            "18/06/2026 12:60:00",
        ],
    )
    def test_r5d7_normalize_iso_date_rejects_out_of_range_time_components(
        self, invalid_ts: str
    ) -> None:
        """R5D-7: out-of-range ISO/DMY time components must NOT silently truncate to date."""
        assert normalize_iso_date(invalid_ts) == invalid_ts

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
            ("n° 10", CivicKey("10", "", "")),
            ("nº 10", CivicKey("10", "", "")),
            ("num. 10", CivicKey("10", "", "")),
            ("num 10/A", CivicKey("10", "A", "")),
            ("civ. 10", CivicKey("10", "", "")),
            ("#10", CivicKey("10", "", "")),
            ("10/A rosso", CivicKey("10", "A", "R")),
            ("10/A/R", CivicKey("10", "A", "R")),
            ("10/1/A", CivicKey("10", "1/A", "")),
            ("sn", CivicKey("SNC", "", "")),
            ("s.n.", CivicKey("SNC", "", "")),
            ("S/N", CivicKey("SNC", "", "")),
            ("S/N/C", CivicKey("SNC", "", "")),
            ("10 int. 3", CivicKey("10", "", "")),
            ("nr. 10", CivicKey("10", "", "")),
            ("nr 10/A", CivicKey("10", "A", "")),
            ("civico 10", CivicKey("10", "", "")),
            ("10/01", CivicKey("10", "1", "")),
            ("10/001", CivicKey("10", "1", "")),
            ("10/0", CivicKey("10", "0", "")),
            ("10/00", CivicKey("10", "0", "")),
            ("10/01/A", CivicKey("10", "1/A", "")),
            ("10A/B", CivicKey("10", "A/B", "")),
            ("10-12/A", CivicKey("10", "12/A", "")),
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

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "abc",
            "/A",
            "10\nrosso",
            "10\r\n",
            "10\tA",
            "10; DROP",
            "10/A;B",
            "10@A",
            "\u0661\u0660",
            "10/\u0661",
            "0",
            "00",
            "0/A",
            "20123 Milano",
            "10/ROMA",
            "10/A/B/C",
            "10/1234",
        ],
    )
    def test_normalize_civico_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError, match="Invalid civic number"):
            normalize_civico(bad)

    def test_normalize_civico_wrong_type_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="Civic number must be a string"):
            normalize_civico(10)  # type: ignore[arg-type]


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

    def test_round2_civic_label_ordinal_multislash_sn_and_highway_cases(self) -> None:
        # Explicit civico leading label stripped
        p_label = parse_address_and_civico("Via Roma", civico="n. 10")
        assert p_label.civico == "10"
        assert p_label.civic_key == CivicKey("10", "", "")

        p_label_deg = parse_address_and_civico("Via Roma", civico="n° 10/A int. 2")
        assert p_label_deg.civico == "10/A"
        assert p_label_deg.civic_key == CivicKey("10", "A", "")
        assert p_label_deg.unit_info == "int. 2"

        # Ordinal floor unit qualifiers
        p_floor_deg = parse_address_and_civico("Via Roma 10 piano 1°")
        assert p_floor_deg.street == "Via Roma"
        assert p_floor_deg.civico == "10"
        assert p_floor_deg.unit_info == "piano 1°"

        p_floor_ord = parse_address_and_civico("Via Roma 10 piano 1º")
        assert p_floor_ord.street == "Via Roma"
        assert p_floor_ord.civico == "10"
        assert p_floor_ord.unit_info == "piano 1º"

        # Multi-slash civici
        p_slash_r = parse_address_and_civico("Via Roma 10/A/R")
        assert p_slash_r.street == "Via Roma"
        assert p_slash_r.civico == "10/A/R"
        assert p_slash_r.civic_key == CivicKey("10", "A", "R")

        p_slash_num = parse_address_and_civico("Via Roma 10/1/A")
        assert p_slash_num.street == "Via Roma"
        assert p_slash_num.civico == "10/1/A"
        assert p_slash_num.civic_key == CivicKey("10", "1/A", "")

        # sn / s.n. inline
        p_sn = parse_address_and_civico("Via Campagna sn")
        assert p_sn.street == "Via Campagna"
        assert p_sn.civic_key == CivicKey("SNC", "", "")

        p_sndot = parse_address_and_civico("Via Campagna s.n.")
        assert p_sndot.street == "Via Campagna"
        assert p_sndot.civic_key == CivicKey("SNC", "", "")

        # Space-separated exponent/color + unit
        p_space_exp = parse_address_and_civico("Via Roma 10 A int. 3")
        assert p_space_exp.street == "Via Roma"
        assert p_space_exp.civico == "10 A"
        assert p_space_exp.civic_key == CivicKey("10", "A", "")
        assert p_space_exp.unit_info == "int. 3"

        p_bis_rosso = parse_address_and_civico("Via Roma 10 bis rosso int. 3")
        assert p_bis_rosso.street == "Via Roma"
        assert p_bis_rosso.civico == "10 bis rosso"
        assert p_bis_rosso.civic_key == CivicKey("10", "BIS", "R")
        assert p_bis_rosso.unit_info == "int. 3"

        # Highway km marker must NOT be split as civico
        p_km = parse_address_and_civico("Strada Statale 16 km 5")
        assert p_km.street == "Strada Statale 16 km 5"
        assert p_km.civico is None
        assert p_km.civic_key is None

        # Numbered highway DUG + trailing civico splits cleanly while bare highway stays unsplit
        p_ss = parse_address_and_civico("Strada Statale 16 14")
        assert p_ss.street == "Strada Statale 16"
        assert p_ss.civico == "14"
        assert p_ss.civic_key == CivicKey("14", "", "")

        p_sp = parse_address_and_civico("Strada Provinciale 42 5")
        assert p_sp.street == "Strada Provinciale 42"
        assert p_sp.civico == "5"
        assert p_sp.civic_key == CivicKey("5", "", "")

    @pytest.mark.parametrize(
        ("raw", "expected_street", "expected_civico", "expected_key"),
        [
            ("Via Torino, 2, 20123 Milano", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino, 2, 20123 Milano MI", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino, 2, 20123 Milano (MI)", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino, 2, 20123", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino, 2/A, 20123, Milano, MI", "Via Torino", "2/A", CivicKey("2", "A", "")),
            ("Via Torino 2, 20123 Milano", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino, 20123 Milano", "Via Torino", None, None),
            ("Via Torino, 20123", "Via Torino", None, None),
        ],
    )
    def test_pasted_address_strips_trailing_cap_and_locality_cleanly(
        self,
        raw: str,
        expected_street: str,
        expected_civico: str | None,
        expected_key: CivicKey | None,
    ) -> None:
        """R3A-3: pasted addresses with CAP/locality must never become civic numbers."""
        parsed = parse_address_and_civico(raw)
        assert parsed.street == expected_street
        assert parsed.civico == expected_civico
        assert parsed.civic_key == expected_key

    def test_non_cap_comma_description_preserved_when_no_civico(self) -> None:
        parsed = parse_address_and_civico("Via Roma, traversa destra")
        assert parsed.street == "Via Roma, traversa destra"
        assert parsed.civico is None
        assert parsed.civic_key is None

    @pytest.mark.parametrize(
        "adversarial",
        [
            "Via Roma 1 " + "p.111 " * 35 + "!",
            "Via Roma 1 " + "p.11 " * 28 + "!",
            "Via Roma 1 " + "p.no1 " * 35 + "!",
            "a " + "p.no1 " * 35 + "!",
            "p.no1 " * 35 + "!",
        ],
    )
    def test_r4a1_unit_qualifier_regex_no_redos(self, adversarial: str) -> None:
        """R4A-1 / R4-CR1: unit regexes must run in linear time (<20ms) on adversarial chains."""
        from fibra_italia_mcp.normalization import _UNIT_ONLY_RE

        start = time.perf_counter()
        parsed = parse_address_and_civico(adversarial)
        elapsed_chain = time.perf_counter() - start
        assert elapsed_chain < 0.02, f"Potential ReDoS in chain parse: {elapsed_chain * 1000:.1f}ms"
        assert parsed.street

        start_comma = time.perf_counter()
        parsed_comma = parse_address_and_civico(f"Via Roma 1, {adversarial}")
        elapsed_comma = time.perf_counter() - start_comma
        assert elapsed_comma < 0.02, f"Potential ReDoS in comma parse: {elapsed_comma * 1000:.1f}ms"
        assert parsed_comma.street

        start_only = time.perf_counter()
        assert _UNIT_ONLY_RE.fullmatch(adversarial) is None
        elapsed_only = time.perf_counter() - start_only
        assert elapsed_only < 0.02, f"Potential ReDoS in _UNIT_ONLY_RE: {elapsed_only * 1000:.1f}ms"

    @pytest.mark.parametrize(
        ("raw", "expected_unit"),
        [
            ("Via Roma 10 p.no 2", "p.no 2"),
            ("Via Roma 10 p.no. 2", "p.no. 2"),
            ("Via Roma 10, p.no 2", "p.no 2"),
            ("Via Roma 10, p.no. 2", "p.no. 2"),
        ],
    )
    def test_r4cr1_pno_unit_qualifiers_strip_cleanly(self, raw: str, expected_unit: str) -> None:
        """R4-CR1: dotless 'p.no 2' and dotted 'p.no. 2' still strip cleanly."""
        parsed = parse_address_and_civico(raw)
        assert parsed.street == "Via Roma"
        assert parsed.civico == "10"
        assert parsed.civic_key == CivicKey("10", "", "")
        assert parsed.unit_info == expected_unit

    @pytest.mark.parametrize(
        ("raw", "expected_street", "expected_civico", "expected_key", "expected_unit_sub"),
        [
            (
                "Via Roma 10, int. 3, 20121 Milano",
                "Via Roma",
                "10",
                CivicKey("10", "", ""),
                "int. 3",
            ),
            (
                "Via Roma, 10, int. 3, Milano",
                "Via Roma",
                "10",
                CivicKey("10", "", ""),
                "int. 3",
            ),
            (
                "Via Roma 10, Scala B, Int. 3, Milano",
                "Via Roma",
                "10",
                CivicKey("10", "", ""),
                "scala b",
            ),
            (
                "Via Roma 10, Scala B, 20121 Milano",
                "Via Roma",
                "10",
                CivicKey("10", "", ""),
                "scala b",
            ),
            (
                "Via Roma 10 / A int. 3",
                "Via Roma",
                "10 / A",
                CivicKey("10", "A", ""),
                "int. 3",
            ),
            (
                "Via Roma 10 - A int. 3",
                "Via Roma",
                "10 - A",
                CivicKey("10", "A", ""),
                "int. 3",
            ),
            (
                "Via Roma S/N int. 2",
                "Via Roma",
                "S/N",
                CivicKey("SNC", "", ""),
                "int. 2",
            ),
            (
                "Via Torino 2, int. 3 - 20123 Milano",
                "Via Torino",
                "2",
                CivicKey("2", "", ""),
                "int. 3",
            ),
        ],
    )
    def test_r4a2_units_before_cap_and_spaced_exponents_or_sn(
        self,
        raw: str,
        expected_street: str,
        expected_civico: str,
        expected_key: CivicKey,
        expected_unit_sub: str,
    ) -> None:
        """R4A-2: unit qualifiers before CAP/city and after spaced exponents or S/N."""
        parsed = parse_address_and_civico(raw)
        assert parsed.street == expected_street
        assert parsed.civico == expected_civico
        assert parsed.civic_key == expected_key
        assert parsed.unit_info is not None
        assert expected_unit_sub in parsed.unit_info.lower()

    @pytest.mark.parametrize(
        ("raw", "expected_street", "expected_civico", "expected_key"),
        [
            ("Via Roma S/N", "Via Roma", "S/N", CivicKey("SNC", "", "")),
            ("Via Roma S/N/C", "Via Roma", "S/N/C", CivicKey("SNC", "", "")),
            ("Via Roma 10A/B", "Via Roma", "10A/B", CivicKey("10", "A/B", "")),
            ("Via Roma 10-12/A", "Via Roma", "10-12/A", CivicKey("10", "12/A", "")),
            ("Via Torino, 2 - 20123 Milano", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Torino 2 - 20123 Milano", "Via Torino", "2", CivicKey("2", "", "")),
            ("Via Roma nr. 10", "Via Roma", "10", CivicKey("10", "", "")),
            ("Via Roma nr 10", "Via Roma", "10", CivicKey("10", "", "")),
            ("Via Roma civico 10", "Via Roma", "10", CivicKey("10", "", "")),
            ("Via Roma, nr. 10", "Via Roma", "10", CivicKey("10", "", "")),
            ("Via Roma, civico 10", "Via Roma", "10", CivicKey("10", "", "")),
        ],
    )
    def test_r4a3_r4d6_sn_compound_exponents_hyphen_cap_and_labels(
        self,
        raw: str,
        expected_street: str,
        expected_civico: str,
        expected_key: CivicKey,
    ) -> None:
        """R4A-3 / R4D-6: S/N, compound exponents, hyphenated CAP paste, nr./civico labels."""
        parsed = parse_address_and_civico(raw)
        assert parsed.street == expected_street
        assert parsed.civico == expected_civico
        assert parsed.civic_key == expected_key

    @pytest.mark.parametrize(
        ("raw", "expected_street", "expected_civico", "expected_key"),
        [
            ("LOCALITA' LAGHI, 197, BIS", "LOCALITA' LAGHI", "197 BIS", CivicKey("197", "BIS", "")),
            (
                "LOCALITA' LAGHI, 197, BIS, 47863 Montecopiolo",
                "LOCALITA' LAGHI",
                "197 BIS",
                CivicKey("197", "BIS", ""),
            ),
            ("VIA ROMA, 10, A", "VIA ROMA", "10 A", CivicKey("10", "A", "")),
            ("VIA ROMA, 10, B", "VIA ROMA", "10 B", CivicKey("10", "B", "")),
            ("VIA ROMA, 10, TER", "VIA ROMA", "10 TER", CivicKey("10", "TER", "")),
            ("VIA ROMA, 10, R", "VIA ROMA", "10 R", CivicKey("10", "", "R")),
            ("VIA ROMA, 10, ROSSO", "VIA ROMA", "10 ROSSO", CivicKey("10", "", "R")),
            ("VIA ROMA, 10, N", "VIA ROMA", "10 N", CivicKey("10", "", "N")),
            ("VIA ROMA, 10, NERO", "VIA ROMA", "10 NERO", CivicKey("10", "", "N")),
            ("VIA ROMA, 10/A, ROSSO", "VIA ROMA", "10/A ROSSO", CivicKey("10", "A", "R")),
            ("VIA ROMA 10, BIS", "VIA ROMA", "10 BIS", CivicKey("10", "BIS", "")),
            ("VIA ROMA, 10, A, ROSSO", "VIA ROMA", "10 A ROSSO", CivicKey("10", "A", "R")),
        ],
    )
    def test_r5a4_r5d2_comma_separated_civic_exponents_and_colors(
        self,
        raw: str,
        expected_street: str,
        expected_civico: str,
        expected_key: CivicKey,
    ) -> None:
        """R5A-4 / R5D-2: comma-separated civic exponents/colors are combined, never dropped."""
        parsed = parse_address_and_civico(raw)
        assert parsed.street == expected_street
        assert parsed.civico == expected_civico
        assert parsed.civic_key == expected_key

    def test_r5d4_hyphen_unit_chain_bare_unit_kw_and_bis_slash_a(self) -> None:
        """R5D-4: hyphenated unit chains, bare unit keyword guard, bis/A inline split, <5ms."""
        p_hyphen = parse_address_and_civico("Via Roma 10 - Scala B - Int. 3")
        assert p_hyphen.street == "Via Roma"
        assert p_hyphen.civico == "10"
        assert p_hyphen.civic_key == CivicKey("10", "", "")
        assert p_hyphen.unit_info is not None
        assert "scala b" in p_hyphen.unit_info.lower()
        assert "int. 3" in p_hyphen.unit_info.lower()

        p_bare_unit = parse_address_and_civico("Via Roma int. 3")
        assert p_bare_unit.street == "Via Roma int. 3"
        assert p_bare_unit.civico is None
        assert p_bare_unit.civic_key is None

        p_bis_a = parse_address_and_civico("Via Roma 10 bis/A")
        assert p_bis_a.street == "Via Roma"
        assert p_bis_a.civico == "10 bis/A"
        assert p_bis_a.civic_key == CivicKey("10", "BIS/A", "")

        p_bis_a_unit = parse_address_and_civico("Via Roma 10 bis/A - Int. 3")
        assert p_bis_a_unit.street == "Via Roma"
        assert p_bis_a_unit.civico == "10 bis/A"
        assert p_bis_a_unit.civic_key == CivicKey("10", "BIS/A", "")
        assert p_bis_a_unit.unit_info == "Int. 3"

        # Adversarial hyphenated unit chain timing (<5ms)
        adversarial = "Via Roma 1 " + "p.1 - " * 40 + "!"
        start = time.perf_counter()
        parse_address_and_civico(adversarial)
        elapsed = time.perf_counter() - start
        assert elapsed < 0.005, f"Potential ReDoS in hyphenated unit regex: {elapsed * 1000:.2f}ms"

    def test_r5_all_normalization_regexes_under_5ms_on_adversarial_inputs(self) -> None:
        """All compiled regexes in normalization.py must stay strictly < 5ms on 256-char inputs."""
        import re

        from fibra_italia_mcp import normalization

        patterns: list[tuple[str, re.Pattern[str]]] = []
        for name, val in vars(normalization).items():
            if isinstance(val, re.Pattern):
                patterns.append((name, val))
            elif isinstance(val, tuple):
                for idx, item in enumerate(val):
                    if isinstance(item, tuple) and item and isinstance(item[0], re.Pattern):
                        patterns.append((f"{name}[{idx}]", item[0]))

        probes = [
            "Via Roma 1 " + "p.1 - " * 42 + "!",
            "Via Roma 1 " + "p.no1 " * 42 + "!",
            "s. " * 85 + "!",
            "1/" + "0" * 250 + "!",
            "10 - " * 51 + "!",
            "2026-06-18T" + "1" * 240 + "!",
            "a" * 255 + "!",
        ]
        assert len(patterns) >= 20
        for name, pat in patterns:
            for probe in probes:
                t0 = time.perf_counter()
                pat.search(probe)
                elapsed = time.perf_counter() - t0
                assert elapsed < 0.005, f"Regex {name} took {elapsed * 1000:.2f}ms on probe"


class TestSharedCrossAdapterHelpers:
    def test_sardegna_province_names_contains_11_historic_and_2026_names(self) -> None:
        assert isinstance(SARDEGNA_PROVINCE_NAMES, frozenset)
        assert len(SARDEGNA_PROVINCE_NAMES) == 11
        assert {"cagliari", "gallura nord est sardegna", "olbia tempio", "sud sardegna"} <= set(
            SARDEGNA_PROVINCE_NAMES
        )

    def test_bilingual_name_variants(self) -> None:
        assert bilingual_name_variants("Bolzano/Bozen") == {"bolzano bozen", "bolzano", "bozen"}
        assert bilingual_name_variants("Valle d'Aosta/Vallée d'Aoste") == {
            "valle d aosta vallee d aoste",
            "valle d aosta",
            "vallee d aoste",
        }
        assert bilingual_name_variants("Milano") == {"milano"}
        assert bilingual_name_variants("   ") == set()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Trentino-Alto Adige/Südtirol", "trentino alto adige"),
            ("P.A. di Bolzano", "pa bolzano"),
            ("P.A. Bolzano", "pa bolzano"),
            ("Provincia Autonoma di Bolzano", "pa bolzano"),
            ("Alto Adige", "pa bolzano"),
            ("Südtirol", "pa bolzano"),
            ("P.A. di Trento", "pa trento"),
            ("Provincia Autonoma di Trento", "pa trento"),
            ("Trentino", "pa trento"),
            ("Val d'Aosta", "valle d aosta"),
            ("Valle d'Aosta/Vallée d'Aoste", "valle d aosta"),
            ("Vallée d'Aoste", "valle d aosta"),
            ("Friuli-Venezia Giulia", "friuli venezia giulia"),
            ("Emilia-Romagna", "emilia romagna"),
            ("Lombardia", "lombardia"),
            ("   ", ""),
        ],
    )
    def test_canonicalize_region_name(self, raw: str, expected: str) -> None:
        assert canonicalize_region_name(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Trentino-Alto Adige/Südtirol", ["trentino alto adige"]),
            ("Valle d'Aosta/Vallée d'Aoste", ["valle d aosta"]),
            ("Bolzano/Bozen", ["pa bolzano"]),
            ("P.A. di Bolzano / P.A. di Trento", ["pa bolzano", "pa trento"]),
            (
                "Piemonte, Liguria, Valle d'Aosta/Vallée d'Aoste",
                ["piemonte", "liguria", "valle d aosta"],
            ),
            ("Lazio; Sardegna", ["lazio", "sardegna"]),
            ("Abruzzo/Molise/Marche", ["abruzzo", "molise", "marche"]),
            ("Lombardia, Lombardia", ["lombardia"]),
        ],
    )
    def test_split_multi_region_text(self, raw: str, expected: list[str]) -> None:
        """R3B-11: split multi-region cells without corrupting bilingual '/' region names."""
        assert split_multi_region_text(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1.234", 1234),
            ("1.234.567", 1234567),
            ("0.123", 0),
            ("12,6", 13),
            ("1.234,5", 1234),
            ("85%", 85),
            (42, 42),
            (42.7, 43),
            ("inf", None),
            ("-inf", None),
            ("nan", None),
            ("1e500", None),
            ("-", None),
            ("N/A", None),
            ("", None),
            (None, None),
            (True, None),
            (False, None),
        ],
    )
    def test_parse_italian_int(self, raw: object, expected: int | None) -> None:
        """R3B-13: Italian thousands dots, decimals, and non-finite guards."""
        assert parse_italian_int(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "allow_thousands_dot", "expected"),
        [
            ("2.500", True, 2500.0),
            ("2.500", False, 2.5),
            ("0.123", True, 0.123),
            ("1.234,56", True, 1234.56),
            ("85,4%", True, 85.4),
            ("1,234.56", True, 1234.56),
            ("inf", True, None),
            ("nan", True, None),
            ("1e500", True, None),
            ("-", True, None),
            (True, True, None),
            (None, True, None),
        ],
    )
    def test_parse_italian_float(
        self, raw: object, allow_thousands_dot: bool, expected: float | None
    ) -> None:
        got = parse_italian_float(raw, allow_thousands_dot=allow_thousands_dot)
        if expected is None:
            assert got is None
        else:
            assert got == pytest.approx(expected)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("FiberCop S.p.A.", "FiberCop"),
            ("FIBERCOP", "FiberCop"),
            ("Open Fiber S.p.A.", "Open Fiber"),
            ("OpenFiber", "Open Fiber"),
            ("Fastweb S.p.A.", "Fastweb"),
            ("Unidata  S.p.A.", "Unidata S.p.A."),
            ("-", None),
            ("N/A", None),
            ("   ", None),
            (None, None),
        ],
    )
    def test_canonicalize_wholesaler(self, raw: str | None, expected: str | None) -> None:
        assert canonicalize_wholesaler(raw) == expected

    def test_decode_csv_bytes_utf8_bom_and_cp1252_fallback(self) -> None:
        utf8_bom = "\ufeffComune,Città\nForlì,10\n".encode()
        assert decode_csv_bytes(utf8_bom) == "Comune,Città\nForlì,10\n"

        cp1252 = "Comune,Città\nForlì,10\n".encode("cp1252")
        assert decode_csv_bytes(cp1252) == "Comune,Città\nForlì,10\n"

    def test_normalize_csv_headers(self) -> None:
        assert normalize_csv_headers(None) == {}
        assert normalize_csv_headers([]) == {}
        headers = normalize_csv_headers(["PRO_COM", "Città / Comune", "pro com", ""])
        assert headers == {
            "pro com": "PRO_COM",
            "citta comune": "Città / Comune",
        }
