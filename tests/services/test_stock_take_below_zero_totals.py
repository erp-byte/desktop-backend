"""Stock Take headline: lines below zero are reported, not netted into stock.

W202 Store on 24 Dec 2026 showed "Current stock 202.20 kg" while its lines held
2,271.72 kg: seven lines below zero (-2,069.52 kg, issued twice or issued before
the receipt was entered) cancelled the rest. The totals now carry the stock on
hand (a line below zero counts as nil) and the lines below zero beside it; the
signed total_weight is kept, since the download and the summary mail add up the
same way.

No database: a stand-in connection answers the three reads fetch_latest_stock
makes (day, totals, page). The SQL itself was checked against the local copy.
"""
from __future__ import annotations

import asyncio
from datetime import date

from app.modules.stock_take.services import latest_stock_service as svc


TOTALS_ROW = {
    "items": 268, "entries": 0, "transactions": 2571,
    "counted_weight": 0.0, "net_adjustment_kg": 202.2,
    "total_weight": 202.2, "total_quantity": 31.0,
    "oldest_counted_date": None, "newest_counted_date": None,
    "stale_items": 0, "never_counted_items": 268,
    "off_grade_weight": 178.4, "off_grade_items": 10,
    "on_hand_weight": 2271.72, "off_grade_on_hand_weight": 178.4,
    "below_zero_weight": -2069.52, "below_zero_items": 7,
}


class FakeConn:
    def __init__(self, totals):
        self.totals = totals
        self.sql: list[str] = []

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        return date(2026, 12, 24)

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        return self.totals

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return []


def run(coro):
    return asyncio.run(coro)


def test_totals_carry_on_hand_and_below_zero_beside_the_signed_net():
    conn = FakeConn(TOTALS_ROW)
    out = run(svc.fetch_latest_stock(conn, warehouse="W202", floor_name="Store"))
    t = out["totals"]
    assert t["total_weight"] == 202.2            # signed net, unchanged
    assert t["on_hand_weight"] == 2271.72
    assert t["off_grade_on_hand_weight"] == 178.4
    assert t["below_zero_weight"] == -2069.52
    assert t["below_zero_items"] == 7
    assert isinstance(t["below_zero_items"], int)


def test_totals_sql_counts_a_line_below_zero_as_nil_in_stock_on_hand():
    conn = FakeConn(TOTALS_ROW)
    run(svc.fetch_latest_stock(conn, warehouse="W202", floor_name="Store"))
    totals_sql = next(s for s in conn.sql if "AS on_hand_weight" in s)
    flat = " ".join(totals_sql.split())
    assert "SUM(total_weight) FILTER (WHERE total_weight > 0), 0) AS on_hand_weight" in flat
    assert "SUM(total_weight) FILTER (WHERE total_weight < 0), 0) AS below_zero_weight" in flat
    assert "COUNT(*) FILTER (WHERE total_weight < 0)::bigint AS below_zero_items" in flat
    assert ("WHERE total_weight > 0 AND k_stock = 'Off Grade/Rejection'), 0) "
            "AS off_grade_on_hand_weight") in flat


def test_missing_figures_read_as_zero():
    row = {k: None for k in TOTALS_ROW}
    out = run(svc.fetch_latest_stock(FakeConn(row)))
    t = out["totals"]
    assert t["on_hand_weight"] == 0.0
    assert t["off_grade_on_hand_weight"] == 0.0
    assert t["below_zero_weight"] == 0.0
    assert t["below_zero_items"] == 0


def test_empty_answer_has_the_same_total_keys():
    full = run(svc.fetch_latest_stock(FakeConn(TOTALS_ROW)))["totals"]
    empty = svc._empty(1, 50, {}, {"sort_by": "totalWeight", "sort_order": "desc"})["totals"]
    assert set(empty) == set(full)
