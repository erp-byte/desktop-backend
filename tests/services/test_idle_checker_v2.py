"""The idle-material check skips articles a v2 job card is using (2026-12-17).

Before: "allocated to an active job card" read the v1 job_card_rm_indent /
job_card_pm_indent tables — dropped on some databases, and empty of every live
card — so material held for a running v2 card was flagged idle.

Now it reads v2 only: an open job_card_v2 (not deleted, not closed / cancelled)
whose RM or PM indent names the article, or a floor requisition for it still
raised or issued. Articles match by UPPER(BTRIM(name)), as requisitions do.

No database: the fake answers each statement by what it reads.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from app.modules.production.services import idle_checker as ic

try:
    import pglast
except ImportError:
    pglast = None


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class _Conn:
    def __init__(self, items, allocated=(), has_requisitions=True):
        self.items = items
        self.allocated = {a.upper() for a in allocated}
        self.has_requisitions = has_requisitions
        self.sql: list[str] = []
        self.args: list[tuple] = []
        self.alerts: list[tuple] = []

    async def fetch(self, sql, *args):
        s = _norm(sql)
        self.sql.append(s)
        assert "FROM floor_inventory" in s
        return self.items

    async def fetchval(self, sql, *args):
        s = _norm(sql)
        self.sql.append(s)
        self.args.append(args)
        if s.startswith("SELECT to_regclass('floor_requisition')"):
            return self.has_requisitions
        if "job_card_rm_indent_v2" in s:
            return args[0].strip().upper() in self.allocated
        if "FROM store_alert" in s:
            return 0
        raise AssertionError(f"unexpected fetchval: {s[:120]}")

    async def execute(self, sql, *args):
        s = _norm(sql)
        self.sql.append(s)
        assert s.startswith("INSERT INTO store_alert")
        self.alerts.append(args)
        return "INSERT 0 1"


def _item(i, sku, days):
    return {"inventory_id": i, "sku_name": sku, "item_type": "RM", "floor_location": "production_floor",
            "quantity_kg": 12.5, "last_updated": datetime.utcnow() - timedelta(days=days)}


def run(coro):
    return asyncio.run(coro)


def test_material_on_an_open_v2_card_is_skipped_and_the_rest_flagged():
    conn = _Conn([_item(1, "Almond Kernel", 4), _item(2, "Cashew W320", 6)],
                 allocated={"ALMOND KERNEL"})
    out = run(ic.check_idle_materials(conn, "cfpl"))
    assert out["skipped_allocated"] == 1 and out["warnings"] == 0 and out["criticals"] == 1
    assert "Cashew W320" in conn.alerts[0][0] and conn.alerts[0][1] == 2

    q = next(s for s in conn.sql if "job_card_rm_indent_v2" in s)
    for part in ("job_card_pm_indent_v2", "FROM floor_requisition fr",
                 "fr.status IN ('raised', 'issued')", "jc.deleted_at IS NULL",
                 "jc.status NOT IN ('closed', 'cancelled')",
                 "UPPER(BTRIM(i.material_sku_name)) = UPPER(BTRIM($1))",
                 "LOWER(jc.entity) = LOWER($2)"):
        assert part in q
    # v1 tables are never read.
    assert not any("job_card_rm_indent " in s or "JOIN job_card jc" in s for s in conn.sql)
    assert ("Almond Kernel", "cfpl") in conn.args


def test_without_the_requisition_table_only_indents_are_read():
    conn = _Conn([_item(1, "Almond Kernel", 4)], has_requisitions=False)
    out = run(ic.check_idle_materials(conn, "cfpl"))
    assert out["warnings"] == 1
    q = next(s for s in conn.sql if "job_card_rm_indent_v2" in s)
    assert "floor_requisition" not in q


def test_the_allocated_sql_parses():
    if pglast is None:
        return
    for with_req in (True, False):
        pglast.parse_sql(ic.allocated_sql(with_req))
