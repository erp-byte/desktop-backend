"""The FG Output breakdown: SFG output and process loss per process.

process_rules.output_template decides the lines — one SFG per raw material for a
step that keeps materials apart, one for a step that combines them — and names
each "<article> · WIP · <short forms>". output_lines stores two figures a line
and returns the totals the screen puts in Process Loss and FG Actual Kg.
"""
import asyncio

import pytest

from app.modules.production.services import output_lines
from app.modules.production.services.process_rules import (
    output_template, process_parts, sfg_name, short_form,
)

run = asyncio.run


def _names(process, fg, rms):
    return [(l["process"], l["sfg_name"], l["is_final"]) for l in output_template(process, fg, rms)]


def test_roasting_makes_one_sfg_per_raw_material():
    assert _names("Roasting", "Premia Trail Mix Bulk", ["Cashew 320", "Pista Kernel"]) == [
        ("Roasting", "Cashew 320 · WIP · Roast", True),
        ("Roasting", "Pista Kernel · WIP · Roast", True),
    ]


def test_mixing_makes_one_common_sfg_named_after_the_product():
    assert _names("Mixing", "Dry Fruit Mix 500 gm", ["Cashew 320", "Raisins"]) == [
        ("Mixing", "Dry Fruit Mix · WIP · Mix", True),
    ]


def test_steps_are_listed_separately_and_the_short_forms_accumulate():
    got = _names("Roasting + Flavouring + Mixing", "Premium Nut Mix 200g", ["Cashew 320", "Almonds"])
    assert got == [
        ("Roasting", "Cashew 320 · WIP · Roast", False),
        ("Roasting", "Almonds · WIP · Roast", False),
        ("Flavouring", "Cashew 320 · WIP · Roast+Flav", False),
        ("Flavouring", "Almonds · WIP · Roast+Flav", False),
        ("Mixing", "Premium Nut Mix · WIP · Roast+Flav+Mix", True),
    ]


def test_after_a_common_step_there_is_one_stream():
    got = _names("Mixing + Roasting", "Seed Mix 250g", ["Chia", "Flax"])
    assert [n for _, n, _ in got] == ["Seed Mix · WIP · Mix", "Seed Mix · WIP · Mix+Roast"]


def test_a_card_that_ends_in_packing_has_no_final_line():
    """Its output is the finished good; the lines are the steps before packing."""
    assert _names("Sorting + Packing", "Natures Raisin 250g (1340519)", ["Afghan Raisins"]) == [
        ("Sorting", "Afghan Raisins · WIP · Sort", False)]
    assert output_template("Packaging", "X 100g", ["A"]) == []
    assert output_template("Flow Wrap", "X 100g", ["A"]) == []


def test_the_same_raw_material_twice_is_one_line_and_none_falls_back_to_the_product():
    assert len(output_template("Sorting", "Dates Ajwa Loose", ["Ajwa Dates", " ajwa  dates "])) == 1
    assert _names("Roasting", "Roasted Cashew 250g", []) == [("Roasting", "Roasted Cashew · WIP · Roast", True)]


@pytest.mark.parametrize("part, want", [
    ("Sorting", "Sort"), ("Roasting", "Roast"), ("De-seeding", "DeSeed"), ("Bar Forming", "Form"),
    ("Krugger", "Krug"), ("X-ray", "Xray"), ("Roast & Flavour/Salt", "RoastFlav"),
    ("Blend & Form", "BlendForm"), ("Hand Rolling", "HandRolling"),
    ("Packaging", None), ("Master Carton", None), ("Sorting & Packeging", None), ("", None),
])
def test_short_forms(part, want):
    assert short_form(part) == want


def test_parts_and_names():
    assert process_parts("Create WIP: Roast & Flavour/Salt") == ["Roast & Flavour/Salt"]
    assert process_parts(" Roasting +  Mixing ") == ["Roasting", "Mixing"]
    assert sfg_name("  Cashew   320 ", ["Roast", "Flav"]) == "Cashew 320 · WIP · Roast+Flav"


# ── the stored breakdown ────────────────────────────────────────────────────

class Conn:
    def __init__(self, process="Roasting + Mixing", rms=("Cashew 320", "Almonds"), exists=True):
        self.card = {"job_card_id": 5, "process_name": process, "fg_sku_name": "Premia Mix 200g",
                     "bom_id": 9, "output_kind": "SFG", "batch_id": 7, "batch_status": "open"} if exists else None
        self.rms = list(rms)
        self.rows: list[dict] = []

    async def fetchrow(self, sql, *args):
        return self.card

    async def fetch(self, sql, *args):
        if "job_card_rm_indent_v2" in sql:
            return [{"material_sku_name": n} for n in self.rms]
        if "job_card_output_line_v2" in sql:
            return self.rows
        raise AssertionError(sql[:70])

    async def execute(self, sql, *args):
        assert sql.startswith("DELETE FROM job_card_output_line_v2")
        self.rows = []

    async def executemany(self, sql, rows):
        for r in rows:
            self.rows.append({"sfg_name": r[5], "sfg_kg": r[6], "process_loss_kg": r[7],
                              "updated_by": r[9], "updated_at": None})


def test_get_lists_every_line_blank_before_anything_is_saved():
    got = run(output_lines.get_lines(Conn(), 5, 7))
    assert [l["sfg_name"] for l in got["lines"]] == [
        "Cashew 320 · WIP · Roast", "Almonds · WIP · Roast", "Premia Mix · WIP · Roast+Mix"]
    assert all(l["sfg_kg"] is None and l["process_loss_kg"] is None for l in got["lines"])
    assert got["totals"] == {"loss_kg": 0.0, "fg_kg": None, "has_final_lines": True}
    assert got["steps"] == ["Roasting", "Mixing"]


def test_save_stores_the_figures_and_totals_them():
    conn = Conn()
    got = run(output_lines.save_lines(conn, 5, 7, [
        {"sfg_name": "Cashew 320 · WIP · Roast", "sfg_kg": 48, "process_loss_kg": 2},
        {"sfg_name": "Almonds · WIP · Roast", "sfg_kg": 29.5, "process_loss_kg": 0.5},
        {"sfg_name": "Premia Mix · WIP · Roast+Mix", "sfg_kg": 77, "process_loss_kg": 0.5},
    ], actor="Leader"))
    # loss: every step's; FG: the last step's line only, not the roasted kg before it.
    assert got["totals"] == {"loss_kg": 3.0, "fg_kg": 77.0, "has_final_lines": True}
    assert len(conn.rows) == 3


def test_a_blank_line_stores_nothing_and_a_made_up_name_is_refused():
    conn = Conn()
    got = run(output_lines.save_lines(conn, 5, 7, [
        {"sfg_name": "Cashew 320 · WIP · Roast", "sfg_kg": None, "process_loss_kg": None},
        {"sfg_name": "Almonds · WIP · Roast", "sfg_kg": 10, "process_loss_kg": None},
    ], actor=None))
    assert [r["sfg_name"] for r in conn.rows] == ["Almonds · WIP · Roast"]
    assert got["totals"]["fg_kg"] is None                    # the final line has no figure yet

    bad = run(output_lines.save_lines(Conn(), 5, 7, [{"sfg_name": "Typed · WIP · X", "sfg_kg": 1}], actor=None))
    assert bad["error"] == "unknown_line"
    neg = run(output_lines.save_lines(Conn(), 5, 7, [{"sfg_name": "Almonds · WIP · Roast", "sfg_kg": -1}], actor=None))
    assert neg["error"] == "bad_qty"


def test_a_card_ending_in_packing_gives_a_loss_total_but_no_fg():
    conn = Conn(process="Sorting + Packing", rms=("Afghan Raisins",))
    got = run(output_lines.save_lines(conn, 5, 7, [
        {"sfg_name": "Afghan Raisins · WIP · Sort", "sfg_kg": 99, "process_loss_kg": 1}], actor=None))
    assert got["totals"] == {"loss_kg": 1.0, "fg_kg": None, "has_final_lines": False}


def test_an_unknown_job_card_or_batch_is_none():
    assert run(output_lines.get_lines(Conn(exists=False), 5, 7)) is None
    assert run(output_lines.save_lines(Conn(exists=False), 5, 7, [], actor=None)) is None
