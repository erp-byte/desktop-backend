"""The cosine name matcher behind the Demand page: the same article typed
differently on two screens must match, and a different article must not."""
from __future__ import annotations

from app.modules.so.services import name_match as NM


def test_normalise_folds_case_punctuation_units_and_plurals():
    assert NM.normalise("  Roasted & Salted  Cashews-W320 ") == "roasted salted cashew w 320"
    assert NM.normalise("Kimia Dates 500GM") == "kimia date 500 g"
    assert NM.normalise("Cashew Kernels 1 Kgs") == "cashew kernel 1 kg"
    assert NM.normalise("Glass") == "glass"
    assert NM.normalise(None) == ""


def test_the_same_name_typed_differently_scores_high():
    assert NM.score("ALMOND 27-30", "Almond 27/30") == 1.0
    assert NM.score("CASHEW W 320", "Cashew W320") == 1.0
    assert NM.score("Kimia Dates 500g", "KIMIA DATES 500 GM") == 1.0
    assert NM.score("ALMONDS CALIFORNIA", "Almond California") == 1.0


def test_word_order_does_not_stop_a_match():
    assert NM.score("ROASTED SALTED CASHEW", "Cashew Roasted & Salted") >= NM.THRESHOLD
    assert NM.score("Fig Dried", "Dried Figs") >= NM.THRESHOLD


def test_an_extra_flavour_word_is_a_different_article():
    assert NM.score("Roasted Cashew", "Roasted Salted Cashew") < NM.THRESHOLD
    assert NM.score("Pumpkin Seeds Raw", "Pumpkin Seeds Roasted") < NM.THRESHOLD
    assert NM.score("Almond", "Almond Roasted") < NM.THRESHOLD


def test_identical_after_normalising_is_one():
    assert NM.score("Kimia Dates 500g", "KIMIA  DATES 500G") == 1.0


def test_different_numbers_never_match():
    # Long names that differ only in pack size or grade: cosine alone scores
    # these above 0.9, which would hand one article's stock to another.
    assert NM.score("Carnival Roasted & Salted Pistachio 200g",
                    "Carnival Roasted & Salted Pistachio 250g") == 0.0
    assert NM.score("Cashew W320", "Cashew W240") == 0.0


def test_a_number_on_one_side_only_never_matches():
    assert NM.score("Almond 27/30", "Almond") == 0.0


def test_unrelated_names_score_low():
    assert NM.score("Cashew W320", "Raisins Black") < NM.THRESHOLD


def test_index_best_picks_the_highest_scoring_name():
    idx = NM.NameIndex(["Almond 27/30", "Almond 30/32", "Cashew W320"])
    assert idx.best("ALMOND 27-30") == ("Almond 27/30", 1.0)
    assert idx.best("Pumpkin Seeds") is None


def test_index_best_respects_the_threshold():
    idx = NM.NameIndex(["Cashew Roasted & Salted"])
    assert idx.best("ROASTED SALTED CASHEW")[0] == "Cashew Roasted & Salted"
    assert idx.best("ROASTED SALTED CASHEW", threshold=0.999) is None


def test_index_ties_go_to_the_alphabetically_first_name():
    idx = NM.NameIndex(["almond b", "Almond B"])
    # Both normalise to the same text: the first spelling given is kept once.
    assert idx.best("ALMOND B") == ("almond b", 1.0)


def test_index_ignores_blank_names():
    idx = NM.NameIndex(["", None, "  ", "Cashew W320"])
    assert idx.names == ["Cashew W320"]
