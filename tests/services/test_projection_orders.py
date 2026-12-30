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


# ── scripted connection ──────────────────────────────────────────────────

class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Conn:
    """Answers each read by the first (kind, marker) whose marker is in the SQL;
    records every call in order. Writes are recorded and accepted."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple] = []

    def transaction(self):
        return _Tx()

    def is_in_transaction(self):
        return True

    async def _answer(self, kind, sql, args):
        s = " ".join(sql.split())
        self.calls.append((kind, s, args))
        for k, marker, val in self.answers:
            if k == kind and marker in s:
                return val(*args) if callable(val) else val
        raise AssertionError(f"unexpected {kind}: {s[:160]}")

    async def fetchrow(self, sql, *args):
        return await self._answer("fetchrow", sql, args)

    async def fetch(self, sql, *args):
        return await self._answer("fetch", sql, args)

    async def fetchval(self, sql, *args):
        return await self._answer("fetchval", sql, args)

    async def execute(self, sql, *args):
        self.calls.append(("execute", " ".join(sql.split()), args))
        return "UPDATE 1"

    def writes(self, marker):
        return [c for c in self.calls if c[0] == "execute" and marker in c[1]]


def _projection(qty=440.0, ordered=300.0, article="Almond Classic 500g", deleted=False):
    return {"projection_id": 41000001, "customer_name": "HW Wellness",
            "article_name": article, "quantity_kg": qty, "ordered_kg": ordered,
            "deleted_at": "2026-12-30" if deleted else None}


def _new_line(kg=150.0, **kw):
    return {"fg_sku_name": "almond classic 500g ", "planned_qty_kg": kg, "planned_qty_units": 300,
            "projection_id": 41000001, "linked_so_fulfillment_ids": [], **kw}


# ── a new line made against a projection ──────────────────────────────────

@pytest.mark.asyncio
async def test_check_new_line_refuses_more_than_remaining():
    conn = Conn([("fetchrow", "FROM projection p", _projection(qty=440, ordered=300))])
    err = await P.check_new_line(conn, _new_line(kg=150))
    assert err["error"] == "projection_line"
    assert "140 kg left" in err["message"]
    # The projection row is locked while its kg is counted.
    assert "FOR UPDATE OF p" in conn.calls[0][1]


@pytest.mark.asyncio
async def test_check_new_line_accepts_what_is_left():
    conn = Conn([("fetchrow", "FROM projection p", _projection(qty=440, ordered=300))])
    assert await P.check_new_line(conn, _new_line(kg=140)) is None


@pytest.mark.asyncio
async def test_check_new_line_refuses_other_article():
    conn = Conn([("fetchrow", "FROM projection p", _projection(article="Cashew 250g"))])
    err = await P.check_new_line(conn, _new_line(kg=10))
    assert err["error"] == "projection_line" and "Cashew 250g" in err["message"]


@pytest.mark.asyncio
async def test_check_new_line_refuses_mixed_projection_and_so_ids():
    conn = Conn([])
    err = await P.check_new_line(conn, _new_line(linked_so_fulfillment_ids=[87234561]))
    assert err["error"] == "projection_line"
    assert conn.calls == []


@pytest.mark.asyncio
async def test_check_new_line_refuses_deleted_projection():
    conn = Conn([("fetchrow", "FROM projection p", _projection(deleted=True))])
    err = await P.check_new_line(conn, _new_line(kg=10))
    assert "not found" in err["message"]


@pytest.mark.asyncio
async def test_check_new_line_ignores_so_lines():
    conn = Conn([])
    assert await P.check_new_line(conn, {"fg_sku_name": "x", "planned_qty_kg": 5,
                                         "linked_so_fulfillment_ids": [1]}) is None
    assert conn.calls == []


# ── the wait ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_waiting_refusal_has_the_exact_message():
    conn = Conn([("fetchrow", "FROM job_card_v2 j", {"projection_id": 41000001, "output_kind": "SFG"})])
    detail = await P.waiting_refusal_for_card(conn, 5001)
    assert detail == {
        "error": "projection_not_linked",
        "message": ("This order was made against a projection. Link it to an SO on SO Creation "
                    "before printing stickers."),
        "projection_id": 41000001,
    }
    assert "NOT EXISTS (SELECT 1 FROM plan_line_so_link" in conn.calls[0][1]


@pytest.mark.asyncio
async def test_waiting_refusal_none_once_linked():
    conn = Conn([("fetchrow", "FROM job_card_v2 j", None)])
    assert await P.waiting_refusal_for_card(conn, 5001) is None


@pytest.mark.asyncio
async def test_packing_only_refusal_skips_producer_cards():
    conn = Conn([("fetchrow", "FROM job_card_v2 j", {"projection_id": 41000001, "output_kind": "SFG"})])
    assert await P.waiting_refusal_for_card(conn, 5001, packing_only=True) is None
    conn = Conn([("fetchrow", "FROM job_card_v2 j", {"projection_id": 41000001, "output_kind": "FG"})])
    assert (await P.waiting_refusal_for_card(conn, 5002, packing_only=True))["error"] == \
        "projection_not_linked"


# ── Link SO ──────────────────────────────────────────────────────────────

LINE = 7101


def _line_row(**kw):
    return {"plan_line_id": LINE, "plan_id": 61000001, "projection_id": 41000001,
            "fg_sku_name": "Almond Classic 500g", "planned_qty_kg": 100.0,
            "planned_qty_units": 1000.0, "linked_so_fulfillment_ids": [],
            "plan_status": "approved", "entity": "cfpl", **kw}


def _so(fid, pend_kg, pend_u=None, *, entity="cfpl", article="Almond Classic 500g",
        customer="HW Wellness", status="open"):
    return {"fid": fid, "entity": entity, "fg_sku_name": article, "customer_name": customer,
            "pending_qty_kg": pend_kg, "pending_qty_units": pend_u, "order_status": status,
            "so_number": f"SO-{fid}"}


def _link_conn(so_rows, links=(), line=None):
    return Conn([
        ("fetchrow", "FROM production_plan_line_v2 l", line or _line_row()),
        ("fetch", "FROM plan_line_so_link WHERE plan_line_id", list(links)),
        ("fetch", "FROM so_fulfillment_v2 sf", so_rows),
        ("fetch", "SELECT so_fulfillment_id, customer_name FROM so_fulfillment_v2",
         lambda fids: [{"so_fulfillment_id": f, "customer_name": next(
             (r["customer_name"] for r in so_rows if r["fid"] == f), "Old Customer")}
             for f in fids]),
    ])


@pytest.fixture
def no_revision_log(monkeypatch):
    from app.modules.production.services import fulfillment_v2
    logged = []

    async def _log(conn, fid, kind, old, new, reason, by):
        logged.append((fid, kind, new, reason, by))
    monkeypatch.setattr(fulfillment_v2, "log_so_revision", _log)
    return logged


@pytest.mark.asyncio
async def test_link_so_partial_leaves_the_rest_unlinked(no_revision_log):
    conn = _link_conn([_so(1, 30, 300)])
    out = await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert out["linked"] == [{"so_fulfillment_id": 1, "so_number": "SO-1",
                              "customer_name": "HW Wellness", "qty_kg": 30.0, "qty_units": 300.0}]
    assert out["unlinked_kg"] == 70.0 and out["unlinked_units"] == 700.0
    take = conn.writes("UPDATE so_fulfillment_v2")
    assert len(take) == 1 and take[0][2] == (30.0, 300.0, 1)
    link = conn.writes("INSERT INTO plan_line_so_link")
    assert len(link) == 1 and link[0][2][:4] == (LINE, 1, 30.0, 300.0)
    assert "ON CONFLICT (plan_line_id, so_fulfillment_id) DO UPDATE" in link[0][1]
    assert no_revision_log == [(1, "qty_change", "+30.000 kg (projection 41000001 linked)",
                                "Link SO", "Planner")]


@pytest.mark.asyncio
async def test_link_so_fills_rows_in_the_order_ticked(no_revision_log):
    conn = _link_conn([_so(1, 60, 600), _so(2, 80)])
    out = await P.link_so(conn, LINE, [2, 1], actor="Planner", actor_user_id=9)
    assert [(p["so_fulfillment_id"], p["qty_kg"]) for p in out["linked"]] == [(2, 80.0), (1, 20.0)]
    assert out["unlinked_kg"] == 0.0


@pytest.mark.asyncio
async def test_link_so_refuses_other_entity_rows(no_revision_log):
    conn = _link_conn([_so(1, 30, entity="cdpl")])
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.status == 409 and e.value.error == "so_row_mismatch"
    assert e.value.details["so_fulfillment_ids"] == [1]
    assert conn.writes("UPDATE so_fulfillment_v2") == []


@pytest.mark.asyncio
async def test_link_so_refuses_other_article_rows(no_revision_log):
    conn = _link_conn([_so(1, 30, article="Cashew 250g")])
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.error == "so_row_mismatch"


@pytest.mark.asyncio
async def test_link_so_refuses_rows_with_nothing_pending(no_revision_log):
    conn = _link_conn([_so(1, 0, 0)])
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.error == "so_no_pending"


@pytest.mark.asyncio
async def test_link_so_refuses_a_normal_line(no_revision_log):
    conn = _link_conn([_so(1, 30)], line=_line_row(projection_id=None))
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.error == "not_a_projection_line"


@pytest.mark.asyncio
async def test_link_so_refuses_when_all_is_linked(no_revision_log):
    conn = _link_conn([_so(1, 30)], links=[{"so_fulfillment_id": 9, "qty_kg": 100.0,
                                             "qty_units": 1000.0}])
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.error == "nothing_to_link"


@pytest.mark.asyncio
async def test_link_so_refuses_a_cancelled_plan(no_revision_log):
    conn = _link_conn([_so(1, 30)], line=_line_row(plan_status="cancelled"))
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    assert e.value.error == "plan_cancelled"


@pytest.mark.asyncio
async def test_link_so_refuses_no_rows():
    with pytest.raises(P.ProjectionRefusal) as e:
        await P.link_so(Conn([]), LINE, [], actor="Planner", actor_user_id=9)
    assert e.value.status == 400 and e.value.error == "no_rows"


@pytest.mark.asyncio
async def test_link_so_reads_links_after_locking_the_line(no_revision_log):
    conn = _link_conn([_so(1, 30)])
    await P.link_so(conn, LINE, [1], actor="Planner", actor_user_id=9)
    kinds = [c[1] for c in conn.calls]
    lock = next(i for i, s in enumerate(kinds) if "FROM production_plan_line_v2 l" in s)
    assert "FOR UPDATE OF l, p" in kinds[lock]
    links = next(i for i, s in enumerate(kinds) if "FROM plan_line_so_link WHERE plan_line_id" in s)
    rows = next(i for i, s in enumerate(kinds) if "FROM so_fulfillment_v2 sf" in s)
    assert lock < links < rows
    assert "FOR UPDATE OF sf" in kinds[rows]


@pytest.mark.asyncio
async def test_link_so_sets_customer_on_line_and_cards(no_revision_log):
    conn = _link_conn([_so(1, 30, customer="HW Wellness"), _so(2, 30, customer="Big Basket")],
                      links=[{"so_fulfillment_id": 9, "qty_kg": 10.0, "qty_units": 100.0}],
                      line=_line_row(linked_so_fulfillment_ids=[9]))
    out = await P.link_so(conn, LINE, [1, 2], actor="Planner", actor_user_id=9)
    assert out["customer_name"] == "Old Customer, HW Wellness, Big Basket"
    line_upd = conn.writes("UPDATE production_plan_line_v2")
    assert line_upd[0][2] == (LINE, [9, 1, 2], "Old Customer, HW Wellness, Big Basket")
    cards = conn.writes("UPDATE job_card_v2")
    assert cards[0][2] == (LINE, "Old Customer, HW Wellness, Big Basket")
    assert "deleted_at IS NULL" in cards[0][1]
