"""raise_for_plan_line + attach_line_requests against a scripted fake connection.

24 Dec 2026: material for a process order can be requested whether or not its
articles have processes or floors yet. A request raised before the first process
has a floor is stored as NO_FLOOR and takes the job card's floor when the card is
made. A request on a line that already has job cards goes straight onto its first
card. The SQL itself runs only on RDS.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.modules.floor_requisition.services import requisition_service as svc
from app.modules.production.services import job_card_v2

COLS = [c.strip() for c in svc.COLS.split(",")]
RAISED_AT = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)
# The arguments of raise_for_plan_line's INSERT, in order (job_card_id is a literal NULL).
INSERT_ARGS = ["requisition_id", "plan_line_id", "plan_id", "warehouse", "floor",
               "material_sku_name", "item_type", "requested_qty", "requested_unit",
               "required_qty", "required_unit", "available_qty", "available_unit",
               "shortage_qty", "shortage_unit", "note", "raised_by"]
DATES = "Dates Seedless"


class FakeConn:
    def __init__(self, *, line, bom, first_card=None, card_floor="Ground Floor"):
        self.line, self.bom = line, bom
        self.first_card, self.card_floor = first_card, card_floor
        self.stored: dict | None = None
        self.calls: list[tuple[str, str, tuple]] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    def _log(self, kind, sql, args):
        s = " ".join(sql.split())
        self.calls.append((kind, s, args))
        return s

    async def fetchrow(self, sql, *args):
        s = self._log("fetchrow", sql, args)
        if "FROM production_plan_line_v2 l" in s:
            return self.line
        if "FROM bom_line" in s:
            return self.bom
        if s.startswith("INSERT INTO floor_requisition"):
            row = dict.fromkeys(COLS)
            row.update(zip(INSERT_ARGS, args))
            row.update(job_card_id=None, status="raised", raised_at=RAISED_AT)
            self.stored = row
            return dict(row)
        if "FROM floor_requisition WHERE requisition_id" in s:
            return dict(self.stored)
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")

    async def fetchval(self, sql, *args):
        s = self._log("fetchval", sql, args)
        if "FROM job_card_v2" in s:
            return self.first_card
        raise AssertionError(f"unexpected fetchval: {s[:90]}")

    async def fetch(self, sql, *args):
        s = self._log("fetch", sql, args)
        if s.startswith("SELECT requisition_id, item_type, status FROM floor_requisition"):
            r = self.stored
            return [] if r is None or r["job_card_id"] is not None else [
                {"requisition_id": r["requisition_id"], "item_type": r["item_type"], "status": r["status"]}]
        raise AssertionError(f"unexpected fetch: {s[:90]}")

    async def execute(self, sql, *args):
        s = self._log("execute", sql, args)
        if s.startswith("UPDATE floor_requisition"):
            rid, card = args[0], args[1]
            if self.stored and self.stored["requisition_id"] == rid and self.stored["job_card_id"] is None:
                self.stored["job_card_id"] = card
                if self.stored["floor"] == svc.NO_FLOOR and self.card_floor:
                    self.stored["floor"] = self.card_floor
            return "UPDATE 1"
        raise AssertionError(f"unexpected execute: {s[:90]}")


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class User:
    full_name, email, phone, user_id = "Planner P", "", "", 7
    allowed_warehouses, allowed_floors, role_ids, is_admin = [], [], [], False


def _line(**over):
    return {"plan_line_id": 41000001, "plan_id": 42000001, "bom_id": 9,
            "fg_sku_name": "True Elements Classic Date Bite 20 g",
            "planned_qty_kg": Decimal("100"), "planned_qty_units": 5000,
            "warehouse": "W-202", "plan_status": "draft", "floor": None, **over}


BOM = {"material_sku_name": DATES, "item_type": "rm", "uom": "KGS",
       "quantity_per_unit": Decimal("0.8"), "loss_pct": Decimal("0")}


@pytest.fixture
def floor_stock(monkeypatch):
    seen = {}

    async def fake(conn, *, warehouse, floor):
        seen["place"] = (warehouse, floor)
        return {"warehouse": warehouse, "floor": floor, "items": seen.get("items", [])}

    async def multiplier(conn, *, fg_sku_name, qty_kg, qty_units):
        return 100.0, "kg", None

    monkeypatch.setattr(svc.floor_stock_service, "fetch_floor_stock", fake)
    monkeypatch.setattr(job_card_v2, "resolve_bom_multiplier", multiplier)
    return seen


def _raise(conn, **kw):
    kw.setdefault("plan_line_id", 41000001)
    kw.setdefault("material_sku_name", DATES)
    kw.setdefault("requested_qty", "30")
    kw.setdefault("note", None)
    return asyncio.run(svc.raise_for_plan_line(conn, User(), **kw))


def test_a_line_with_no_floor_or_process_is_still_requested(floor_stock):
    out = _raise(FakeConn(line=_line(floor=None), bom=BOM))
    assert out["floor"] == svc.NO_FLOOR
    assert out["warehouse"] == "W202" and out["job_card_id"] is None
    assert (out["requested_qty"], out["requested_unit"]) == (30.0, "kg")
    assert (out["required_qty"], out["available_qty"]) == (80.0, 0.0)
    assert "place" not in floor_stock          # there is no floor to read stock for


def test_a_blank_floor_counts_as_no_floor(floor_stock):
    out = _raise(FakeConn(line=_line(floor="   "), bom=BOM))
    assert out["floor"] == svc.NO_FLOOR and "place" not in floor_stock


def test_a_line_with_a_floor_reads_that_floors_stock(floor_stock):
    floor_stock["items"] = [{"item_name": DATES, "stock_type": "Fresh Stock",
                             "available_kg": 12.5, "available_quantity": 0}]
    out = _raise(FakeConn(line=_line(floor=" First Floor "), bom=BOM))
    assert floor_stock["place"] == ("W202", "First Floor")
    assert out["floor"] == "First Floor" and out["available_qty"] == 12.5


def test_a_line_that_has_job_cards_gets_the_request_on_its_first_card(floor_stock):
    conn = FakeConn(line=_line(floor=None), bom=BOM, first_card=55500001, card_floor="Second Floor")
    out = _raise(conn)
    assert out["job_card_id"] == 55500001
    assert out["floor"] == "Second Floor"
    assert out["plan_line_id"] == 41000001


def test_a_line_without_job_cards_keeps_the_request_on_the_line(floor_stock):
    conn = FakeConn(line=_line(floor="First Floor"), bom=BOM, first_card=None)
    out = _raise(conn)
    assert out["job_card_id"] is None
    assert not any(k == "execute" for k, _, _ in conn.calls)


def test_a_cancelled_process_order_is_still_refused(floor_stock):
    with pytest.raises(svc.RequisitionError) as exc:
        _raise(FakeConn(line=_line(plan_status="cancelled"), bom=BOM))
    assert exc.value.error == "plan_cancelled"


def test_attaching_fills_in_the_job_cards_floor_only_for_no_floor_requests():
    conn = FakeConn(line=_line(), bom=BOM)
    conn.stored = dict.fromkeys(COLS)
    conn.stored.update(requisition_id=1, job_card_id=None, floor=svc.NO_FLOOR, item_type="RM", status="raised")
    assert asyncio.run(svc.attach_line_requests(conn, 41000001, rm_job_card_id=55500001)) == 1
    upd = next(c for c in conn.calls if c[0] == "execute")
    assert upd[2][:3] == (1, 55500001, svc.NO_FLOOR)
    assert "floor = CASE WHEN floor = $3" in upd[1]
