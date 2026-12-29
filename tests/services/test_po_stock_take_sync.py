"""Material In -> Stock Take: where a PO's boxes go in Stock Take, and how the
boxes to post are grouped into ledger entries (one per item, place and direction).

The database half (sync_po, the hook in the box saves) is in
test_po_stock_take_sync_pg.py.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.purchase.services.stock_take_sync import (
    BoxState,
    Posting,
    place_label,
    plan_postings,
    stock_take_place,
)


@pytest.mark.parametrize("warehouse, place", [
    ("W202", ("W202", "Store")),
    ("W-202", ("W202", "Store")),
    ("A185", ("A185", "A185 Stores")),
    ("Savla D-39", ("D39", "Savla")),
    ("D-39", ("D39", "Savla")),
    ("Savla D-514", ("D514", "Savla")),
    ("Savla Bond", ("D514", "Savla Bond")),
    ("Rishi", ("RISHI", "Rishi")),
    ("Eskimo", ("ESKIMO", "Eskimo")),
    ("PM Cold Storage", ("PM COLD", "PM Cold")),
    ("Sheetal Cold", ("SHEETAL COLD", "Sheetal Cold")),
    ("SHEETAl COLD", ("SHEETAL COLD", "Sheetal Cold")),
    ("Supreme", ("SUPREME", "Supreme")),
    ("F53", ("F53", "F53")),
    ("A101", ("A101", "A101")),
    ("A68", ("A68", "A68")),
    ("Unazo", ("UNAZO", "Unazo")),
])
def test_each_inward_warehouse_has_its_stock_take_place(warehouse, place):
    assert stock_take_place(warehouse) == place


@pytest.mark.parametrize("warehouse", [None, "", "  ", "Cold Storage", "Nowhere"])
def test_no_place_for_a_blank_unknown_or_legacy_warehouse(warehouse):
    assert stock_take_place(warehouse) is None


def test_place_label():
    assert place_label("W202", "Store") == "W202 · Store"
    assert place_label("D39", "Savla") == "Savla D-39 · Savla"
    assert place_label("F53", "F53") == "F53"


def box(item="CASHEW W320", kg="9.5", wh="W202", loc="Store"):
    return BoxState(item_name=item, material_type="RM", item_category="CASHEW",
                    item_subcategory="W320", warehouse=wh, location=loc, qty_kg=Decimal(kg))


def test_new_boxes_of_one_item_make_one_addition():
    want = {"b1": box(kg="9.5"), "b2": box(kg="9.5"), "b3": box(kg="10")}
    [p] = plan_postings(want, {})
    assert (p.operation, p.item_name, p.warehouse, p.location, p.units, p.qty_kg) == \
        ("ADDITION", "CASHEW W320", "W202", "Store", 3, Decimal("29.0"))
    assert sorted(p.box_ids) == ["b1", "b2", "b3"]
    assert (p.material_type, p.item_category, p.item_subcategory) == ("RM", "CASHEW", "W320")


def test_each_item_gets_its_own_addition():
    want = {"b1": box(), "b2": box(item="ALMONDS", kg="25")}
    got = [(p.operation, p.item_name, p.units, p.qty_kg) for p in plan_postings(want, {})]
    assert got == [("ADDITION", "ALMONDS", 1, Decimal("25")), ("ADDITION", "CASHEW W320", 1, Decimal("9.5"))]


def test_nothing_changed_posts_nothing():
    state = {"b1": box(), "b2": box()}
    assert plan_postings(state, dict(state)) == []


def test_a_new_type_or_group_alone_posts_nothing():
    """A PO re-upload can re-match a line to another group; the stock is the same."""
    regrouped = BoxState(item_name="CASHEW W320", material_type="FG", item_category="NUTS",
                         item_subcategory="", warehouse="W202", location="Store", qty_kg=Decimal("9.5"))
    assert plan_postings({"b1": regrouped}, {"b1": box()}) == []


def test_a_weight_change_takes_out_the_old_and_adds_the_new():
    got = [(p.operation, p.units, p.qty_kg) for p in plan_postings({"b1": box(kg="9.8")}, {"b1": box(kg="9.5")})]
    assert got == [("SUBTRACTION", 1, Decimal("9.5")), ("ADDITION", 1, Decimal("9.8"))]


def test_a_place_change_moves_the_box():
    got = [(p.operation, p.warehouse, p.location) for p in
           plan_postings({"b1": box(wh="D514", loc="Savla Bond")}, {"b1": box()})]
    assert got == [("SUBTRACTION", "W202", "Store"), ("ADDITION", "D514", "Savla Bond")]


def test_a_deleted_box_is_taken_out():
    [p] = plan_postings({"b2": box(kg="9.5")}, {"b1": box(kg="9.5"), "b2": box(kg="9.5")})
    assert (p.operation, p.units, p.qty_kg, p.box_ids) == ("SUBTRACTION", 1, Decimal("9.5"), ["b1"])


def test_new_and_deleted_boxes_of_one_item_make_one_of_each():
    got = [(p.operation, p.units, p.qty_kg) for p in
           plan_postings({"b2": box(kg="10"), "b3": box(kg="11")}, {"b1": box(kg="9.5")})]
    assert got == [("SUBTRACTION", 1, Decimal("9.5")), ("ADDITION", 2, Decimal("21"))]


def test_postings_are_plain_values():
    [p] = plan_postings({"b1": box()}, {})
    assert isinstance(p, Posting)
