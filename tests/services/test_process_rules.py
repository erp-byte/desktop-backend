"""One common SFG, or one per product (services/process_rules).

Decided 21 Dec 2026: Mixing, Blending, Bar Forming, Krugger, Stuffing, Enrobing
and Chocolate turn their inputs into ONE output; every other process keeps each
product's material apart. A merged process card has a shared SFG only for the
first kind; for the rest each product keeps its own SFG, and a box printed on the
card says which product it is for.
"""
import asyncio

import pytest

from app.modules.production.services import process_rules, sfg_box_service
from app.modules.production.services.process_rules import is_common_sfg_process

run = asyncio.run


@pytest.mark.parametrize("name", [
    "Mixing", "Blending", "Bar Forming", "Krugger", "Stuffing", "Enrobing", "Chocolate",
    # the route master's spellings and combined steps
    "Create WIP: Blend & Form", "Enrobe / Choco-Coat", "Mixing + Krugger", "Kruger",
    "  blending ", "bar_forming", "Roasting + Mixing",
])
def test_these_make_one_common_sfg(name):
    assert is_common_sfg_process(name) is True


@pytest.mark.parametrize("name", [
    "Sorting", "Roasting", "De-seeding", "Blanching", "Slicing", "Dicing", "Slivering",
    "Flavouring", "Weighing", "X-ray", "Packaging", "Bulk Packaging", "Flow Wrap",
    "Monocarton", "Master Carton", "Sorting + Packing", "Roast & Flavour/Salt",
    "Create WIP: Roasting", "", None,
])
def test_these_keep_one_sfg_per_product(name):
    assert is_common_sfg_process(name) is False


def test_the_list_is_the_seven_that_were_agreed():
    assert set(process_rules.COMMON_SFG_PROCESSES) == {
        "Mixing", "Blending", "Bar Forming", "Krugger", "Stuffing", "Enrobing", "Chocolate"}
    assert all(is_common_sfg_process(p) for p in process_rules.COMMON_SFG_PROCESSES)


class _Conn:
    """A merged process card and the packaging cards hanging off it."""

    def __init__(self, jc, consumers):
        self.jc, self.consumers = jc, consumers

    async def execute(self, sql, *args):
        return "OK"

    async def fetchrow(self, sql, *args):
        return self.jc

    async def fetch(self, sql, *args):
        assert "prev_job_card_id" in sql, sql[:80]
        return self.consumers


def _card(**over):
    return {"job_card_id": 10, "job_card_number": "MPG-1-P1", "fg_sku_name": "Dates Ajwa Loose",
            "output_kind": "WIP", "output_code": None, "entity": "cfpl", "floor": "Lower Basement",
            "stage": "sorting", "status": "in_progress", "process_group_id": 77, **over}


CONSUMERS = [
    {"job_card_id": 21, "plan_line_id": 1, "fg_sku_name": "Dates Ajwa Loose", "input_code": "SFG0101"},
    {"job_card_id": 22, "plan_line_id": 2, "fg_sku_name": "Dates Mabroom Loose", "input_code": None},
]


def test_each_product_is_an_output_under_its_own_sfg_or_its_own_name():
    out = run(process_rules.separate_outputs(_Conn(_card(), CONSUMERS), 10))
    assert [(o["job_card_id"], o["sfg_code"]) for o in out] == [
        (21, "SFG0101"), (22, "Dates Mabroom Loose")]


def test_a_box_on_a_separate_sfg_card_must_say_which_product_it_is_for():
    conn = _Conn(_card(), CONSUMERS)
    res = run(sfg_box_service.create_wip_boxes(conn, 10, [{"net_weight": 5, "batch_id": 1}]))
    assert res["error"] == "article_required"
    assert "Dates Ajwa Loose" in res["message"] and "Dates Mabroom Loose" in res["message"]


def test_a_box_for_a_product_not_on_the_card_is_refused():
    conn = _Conn(_card(), CONSUMERS)
    res = run(sfg_box_service.create_wip_boxes(
        conn, 10, [{"net_weight": 5, "batch_id": 1, "for_job_card_id": 999}]))
    assert res["error"] == "article_required"


def test_a_card_with_no_sfg_and_no_merged_products_still_says_so():
    conn = _Conn(_card(process_group_id=None), [])
    res = run(sfg_box_service.create_wip_boxes(conn, 10, [{"net_weight": 5, "batch_id": 1}]))
    assert res["error"] == "no_sfg_code"
