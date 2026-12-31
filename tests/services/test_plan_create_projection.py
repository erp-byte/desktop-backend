"""POST /plans-v2 with a line made against a projection: no SO reservation,
and a projection the line can't be made against refuses the whole create."""
from __future__ import annotations

from tests.services.test_plan_create_rollback import FakeConn, _body, _expect_400, _post


class ProjectionConn(FakeConn):
    def __init__(self, *, remaining=440.0, **kw):
        super().__init__(**kw)
        self.remaining = remaining
        self.line_inserts: list[tuple] = []

    async def fetchrow(self, sql, *args):
        if "FROM projection p" in sql:
            return {"projection_id": args[0], "customer_name": "HW Wellness",
                    "article_name": "Almond Classic 500g", "quantity_kg": 440.0,
                    "ordered_kg": 440.0 - self.remaining, "deleted_at": None}
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        if "SUM(l.planned_qty_kg)" in sql:
            return 440.0 - self.remaining
        if "INSERT INTO production_plan_line_v2" in sql:
            self.line_inserts.append(args)
        return await super().fetchval(sql, *args)


def _pline(kg=100.0):
    return {"fg_sku_name": "Almond Classic 500g", "customer_name": "HW Wellness",
            "planned_qty_kg": kg, "planned_qty_units": 200, "projection_id": 41000001,
            "linked_so_fulfillment_ids": []}


def test_create_plan_skips_reservation_for_projection_line():
    conn = ProjectionConn(boms={"Almond Classic 500g": 77})
    out = _post(conn, _body(_pline(100)))
    assert out["plan_id"] and len(out["plan_line_ids"]) == 1
    tables = [t for t, _ in conn.committed]
    assert "so_fulfillment_v2.planned_qty" not in tables
    # projection_id is stored on the line.
    assert conn.line_inserts[0][-1] == 41000001


def test_create_plan_returns_projection_line_error():
    conn = ProjectionConn(remaining=50.0, boms={"Almond Classic 500g": 77})
    exc = _expect_400(conn, _body(_pline(100)), "projection_line")
    assert "50 kg left" in exc.detail["message"]
    assert conn.committed == []
