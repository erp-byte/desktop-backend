"""Process orders made against a projection (services/projection_orders.py).

A projection line holds on its SO rows only what Link SO moved there, recorded
row by row in plan_line_so_link; the rest of its qty is still the projection's.
These tests pin the splits and, with scripted connections, the database steps.
"""
from __future__ import annotations

import pytest

from app.modules.production.services import projection_orders as P
from app.modules.production.services import so_reservation as R


# ── split_link: the line's unlinked kg fills the ticked SO rows in turn ─────

def test_link_fills_each_row_in_turn_and_pcs_follow_kg():
    assert P.split_link(100, 1000, [(1, 60, 600), (2, 80, None)]) == [
        (1, 60.0, 600.0), (2, 40.0, 400.0)]


def test_link_partial_leaves_the_rest_unlinked():
    assert P.split_link(100, 1000, [(1, 30, 300)]) == [(1, 30.0, 300.0)]


def test_link_skips_rows_with_nothing_pending():
    assert P.split_link(100, 1000, [(1, 0, 0), (2, 50, 500)]) == [(2, 50.0, 500.0)]


def test_link_caps_pcs_at_the_rows_pending_pcs():
    assert P.split_link(10, 100, [(1, 10, 40)]) == [(1, 10.0, 40.0)]


def test_link_last_part_takes_the_pcs_left():
    # 100 kg / 999 pcs over 3 x 33.333 kg: pcs land exactly on 999.
    parts = P.split_link(100, 999, [(1, 33.333, None), (2, 33.333, None), (3, 50, None)])
    assert [p[1] for p in parts] == [33.333, 33.333, 33.334]
    assert round(sum(p[2] for p in parts), 3) == 999


def test_link_nothing_unlinked_links_nothing():
    assert P.split_link(0, 0, [(1, 50, 500)]) == []


# ── trim_links: a projection line cut below what it has linked ──────────────

LINKS = {1: (60.0, 600.0), 2: (40.0, 400.0)}


def test_trim_nothing_while_the_links_fit():
    assert P.trim_links(LINKS, new_kg=150, new_units=1500) == {}


def test_trim_gives_back_the_excess_by_share():
    assert P.trim_links(LINKS, new_kg=50, new_units=500) == {1: (30.0, 300.0), 2: (20.0, 200.0)}


def test_trim_to_nothing_gives_back_every_row():
    assert P.trim_links(LINKS, new_kg=0, new_units=0) == LINKS


def test_trim_kg_and_pcs_apart():
    # Only the pcs went below what is linked.
    assert P.trim_links(LINKS, new_kg=100, new_units=900) == {1: (0.0, 60.0), 2: (0.0, 40.0)}


def test_over_order_is_an_over_allocation():
    # Every caller of so_reservation already answers OverAllocation with 400.
    assert issubclass(P.ProjectionOverOrder, R.OverAllocation)


def test_refusal_detail_carries_error_message_and_details():
    r = P.ProjectionRefusal(409, "nothing_to_link", "Nothing is left to link.", plan_line_id=5)
    assert r.as_detail() == {"error": "nothing_to_link", "message": "Nothing is left to link.",
                             "plan_line_id": 5}
