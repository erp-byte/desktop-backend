"""Preview (or read back) 165_stock_take_duplicate_issue_reversal.sql.

The migration reverses hand-posted Stock Take issues that duplicate a floor
requisition issue (the store pressed Issue on the requisition, which takes the
stock off by itself, and also posted "Issued To 1st Floor" by hand). It runs at
server start, once.

Before the deploy, this runs the migration inside a transaction on the database
the server uses (DATABASE_URL in backend/.env), prints every hand entry it would
reverse or leave alone, with the line's stock before and after, and ROLLS BACK:
nothing is written.

After the deploy (the migration is recorded in startup_migration), it prints
what was done, from the log table stocktake_duplicate_issue_fix.

    cd backend
    .venv/bin/python scripts/preview_duplicate_issue_fix.py              # print
    .venv/bin/python scripts/preview_duplicate_issue_fix.py --out fix.xlsx   # and save
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncpg  # noqa: E402

from app.config import Settings  # noqa: E402
from app.db.startup_migrations import read_file  # noqa: E402
from app.modules.stock_take.services.latest_stock_service import fetch_latest_stock  # noqa: E402

MIGRATION = "165_stock_take_duplicate_issue_reversal.sql"
IST = timezone(timedelta(hours=5, minutes=30))

LOG_SQL = """
    SELECT f.status, f.item_name, f.warehouse, f.location, f.stock_type, f.to_floor,
           f.manual_txn_code, f.manual_at, f.manual_by, f.manual_kg, f.manual_units,
           f.manual_reason, f.requisition_nos, f.requisition_kg,
           f.reversal_txn_code, f.note, f.fixed_at
      FROM stocktake_duplicate_issue_fix f
     ORDER BY f.warehouse, f.location, f.item_name, f.manual_at
"""

COLUMNS = ("status", "item_name", "warehouse", "location", "to_floor", "manual_txn_code",
           "manual_at", "manual_by", "manual_kg", "manual_reason", "requisition_nos",
           "requisition_kg", "reversal_txn_code", "stock_before_kg", "stock_after_kg", "note")


async def line_stock(conn: asyncpg.Connection, places: set[tuple[str, str]]) -> dict[tuple, float]:
    """Current kg of every line at these places, keyed (warehouse, floor, item, stock type)."""
    out: dict[tuple, float] = {}
    for wh, fl in sorted(places):
        page = await fetch_latest_stock(conn, warehouse=wh, floor_name=fl, page_size=10000)
        for it in page["items"]:
            out[(wh.upper(), fl.upper(), it["item_name"].strip().upper(), it["stock_type"])] = it["total_weight"]
    return out


def key(r: dict) -> tuple:
    return (r["warehouse"].replace("-", "").upper(), r["location"].upper(),
            r["item_name"].strip().upper(), r["stock_type"])


async def main(out: str | None) -> None:
    dsn = Settings().DATABASE_URL
    conn = await asyncpg.connect(dsn)
    try:
        host = conn._addr[0] if isinstance(conn._addr, tuple) else str(conn._addr)
        applied = await conn.fetchval(
            "SELECT applied_at FROM startup_migration WHERE filename = $1", MIGRATION) \
            if await conn.fetchval("SELECT to_regclass('startup_migration') IS NOT NULL") else None
        print(f"database host: {host}")

        tr = conn.transaction()
        await tr.start()
        try:
            if applied:
                print(f"{MIGRATION} was applied at {applied}; showing its log.\n")
                rows = [dict(r) for r in await conn.fetch(LOG_SQL)]
                for r in rows:
                    r["stock_before_kg"] = r["stock_after_kg"] = None
            else:
                print(f"{MIGRATION} is NOT applied yet: PREVIEW, rolled back, nothing written.\n")
                had_log = await conn.fetchval(
                    "SELECT to_regclass('stocktake_duplicate_issue_fix') IS NOT NULL")
                before_ids = set()
                if had_log:
                    before_ids = {r["manual_txn_code"] for r in await conn.fetch(
                        "SELECT manual_txn_code FROM stocktake_duplicate_issue_fix")}
                await conn.execute(read_file(MIGRATION))
                rows = [dict(r) for r in await conn.fetch(LOG_SQL)
                        if r["manual_txn_code"] not in before_ids]
                places = {(k[0], k[1]) for k in map(key, rows)}
                after = await line_stock(conn, places)
                await tr.rollback()
                tr = conn.transaction()
                await tr.start()
                before = await line_stock(conn, places)
                for r in rows:
                    r["stock_before_kg"] = before.get(key(r))
                    r["stock_after_kg"] = after.get(key(r))
        finally:
            await tr.rollback()
    finally:
        await conn.close()

    rev = [r for r in rows if r["status"] == "reversed"]
    left = [r for r in rows if r["status"] != "reversed"]
    print(f"{len(rev)} hand entries reversed ({sum(float(r['manual_kg']) for r in rev):,.2f} kg back), "
          f"{len(left)} left to check by hand\n")
    for r in rows:
        stock = ""
        if r["stock_before_kg"] is not None or r["stock_after_kg"] is not None:
            stock = f"  line {r['stock_before_kg'] or 0:,.2f} -> {r['stock_after_kg'] or 0:,.2f} kg"
        print(f"[{r['status']}] {r['warehouse']} / {r['location']}  {r['item_name']}{stock}")
        print(f"    hand entry {r['manual_txn_code']}  {r['manual_at'].astimezone(IST):%d %b %H:%M} IST  {float(r['manual_kg']):,.2f} kg"
              f"  \"{r['manual_reason']}\"  by {r['manual_by']}")
        print(f"    requisition(s) {', '.join(r['requisition_nos'])} to {r['to_floor']}: "
              f"{float(r['requisition_kg']):,.2f} kg   {r['note']}")
    if out:
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Duplicate issues"
        ws.append(list(COLUMNS))
        for r in rows:
            ws.append([", ".join(r[c]) if c == "requisition_nos"
                       else (r[c].astimezone(IST).replace(tzinfo=None) if c == "manual_at" and r[c] else
                             (float(r[c]) if c in ("manual_kg", "requisition_kg") else r.get(c)))
                       for c in COLUMNS])
        wb.save(out)
        print(f"\nsaved {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", help="also save the list as .xlsx")
    asyncio.run(main(ap.parse_args().out))
