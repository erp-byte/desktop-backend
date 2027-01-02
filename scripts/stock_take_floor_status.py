"""Stock Take floor report: the last entry on each floor. Read-only.

For every place (warehouse + floor) it prints who made the last Stock Take
entry and when (IST), newest first: W202, then A185, then the other sites
(cold stores, PM, ...). Then the W202 / A185 floors with no entry for --idle
days or more, and the cold storage report loads of the last 12 days.

Nothing is written: every read runs in a READ ONLY transaction on the database
the server uses (DATABASE_URL in backend/.env).

    cd ~/backend
    venv/bin/python scripts/stock_take_floor_status.py
    venv/bin/python scripts/stock_take_floor_status.py --idle 4
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncpg  # noqa: E402

from app.config import Settings  # noqa: E402
from app.modules.stock_take.floors import MERGED_FLOORS, WAREHOUSE_LABELS  # noqa: E402

# Floors merged into others (A185, 18 Nov 2026) are left out: nobody posts there.
# Rows no person typed on a floor: the 18 Nov 2026 A185 floor merge (entry_id
# MRGmmdd, written as Admin) and migration 165's reversals of duplicate issues.
LAST_ENTRY_SQL = """
WITH e AS (
  SELECT *, REPLACE(UPPER(BTRIM(warehouse)), '-', '') AS k_wh,
            COALESCE(UPPER(BTRIM(floor_name)), '')   AS k_fl,
            (created_at AT TIME ZONE 'Asia/Kolkata') AS ist_at
    FROM new_stock_entries
   WHERE (status IS NULL OR status != 'draft')
     AND COALESCE(entry_id, '') NOT LIKE 'MRG%'
     AND COALESCE(entered_by, '') != 'Duplicate issue fix'
)
SELECT DISTINCT ON (k_wh, k_fl)
       k_wh, k_fl, BTRIM(floor_name) AS floor, entered_by,
       to_char(ist_at, 'DD Mon, HH24:MI') AS at_txt, ist_at,
       (now() AT TIME ZONE 'Asia/Kolkata')::date - ist_at::date AS days_ago,
       COUNT(*) FILTER (WHERE ist_at::date = (now() AT TIME ZONE 'Asia/Kolkata')::date)
           OVER (PARTITION BY k_wh, k_fl) AS n_today
  FROM e
 ORDER BY k_wh, k_fl, created_at DESC, id DESC
"""

# Today's "checked - no movement" reports (migration 142).
CHECKS_SQL = """
SELECT REPLACE(UPPER(BTRIM(warehouse)), '-', '') AS k_wh, UPPER(BTRIM(floor_name)) AS k_fl,
       status, checked_by,
       to_char(checked_at AT TIME ZONE 'Asia/Kolkata', 'HH24:MI') AS checked_txt,
       decided_by
  FROM stocktake_floor_checks
 WHERE check_day = (now() AT TIME ZONE 'Asia/Kolkata')::date
"""

COLD_SQL = """
SELECT to_char((created_at AT TIME ZONE 'Asia/Kolkata')::date, 'DD Mon (Dy)') AS day,
       string_agg(DISTINCT REPLACE(UPPER(BTRIM(warehouse)), '-', ''), ', ') AS stores,
       count(*) AS lines
  FROM new_stock_entries
 WHERE COALESCE(source_kind, 'COUNT') = 'COUNT'
   AND REPLACE(UPPER(BTRIM(warehouse)), '-', '') IN
       ('D39', 'D514', 'ESKIMO', 'RISHI', 'SUPREME', 'PM COLD', 'SHEETAL COLD')
   AND created_at >= now() - interval '12 days'
 GROUP BY (created_at AT TIME ZONE 'Asia/Kolkata')::date
 ORDER BY (created_at AT TIME ZONE 'Asia/Kolkata')::date
"""

FLOOR_SITES = ("W202", "A185")


def site_order(k_wh: str) -> tuple[int, str]:
    return (FLOOR_SITES.index(k_wh), "") if k_wh in FLOOR_SITES else (len(FLOOR_SITES), k_wh)


def table(rows: list[tuple[str, ...]], head: tuple[str, ...]) -> str:
    widths = [max(len(str(x)) for x in col) for col in zip(head, *rows)]
    line = lambda r: "  ".join(str(x).ljust(w) for x, w in zip(r, widths)).rstrip()  # noqa: E731
    return "\n".join([line(head), line(tuple("-" * w for w in widths)), *map(line, rows)])


async def main(idle_days: int) -> None:
    url = Settings().DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(url, timeout=20)
    try:
        async with conn.transaction(readonly=True):
            now_txt = await conn.fetchval(
                "SELECT to_char(now() AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY, HH24:MI')")
            has_checks = await conn.fetchval("SELECT to_regclass('stocktake_floor_checks') IS NOT NULL")
            checks = {(r["k_wh"], r["k_fl"]): r for r in await conn.fetch(CHECKS_SQL)} if has_checks else {}
            rows = [r for r in await conn.fetch(LAST_ENTRY_SQL)
                    if r["k_fl"] not in MERGED_FLOORS.get(r["k_wh"], {})]
            cold = await conn.fetch(COLD_SQL)
    finally:
        await conn.close()

    print(f"Stock Take floor report, {now_txt} IST  (database host: {urlparse(url).hostname})")
    by_site: dict[str, list] = {}
    for r in rows:
        by_site.setdefault(r["k_wh"], []).append(r)

    for k_wh in sorted(by_site, key=site_order):
        out = []
        for r in sorted(by_site[k_wh], key=lambda r: r["ist_at"], reverse=True):
            c = checks.get((r["k_wh"], r["k_fl"]))
            check = f"checked {c['checked_txt']} by {c['checked_by']} ({c['status']})" if c else ""
            out.append((r["floor"] or "-", r["entered_by"] or "-", r["at_txt"],
                        str(r["n_today"]) if r["n_today"] else "", check))
        label = WAREHOUSE_LABELS.get(k_wh, k_wh)
        print(f"\n{label}" if label == k_wh else f"\n{label} ({k_wh})")
        print(table(out, ("Floor", "Last entry by", "When", "Today", "No-movement check")))

    idle = [r for r in rows if r["k_wh"] in FLOOR_SITES and r["days_ago"] >= idle_days]
    print(f"\nW202 / A185 floors with no entry for {idle_days}+ days")
    if idle:
        idle.sort(key=lambda r: (site_order(r["k_wh"]), -r["days_ago"]))
        print(table([(r["k_wh"], r["floor"] or "-", r["entered_by"] or "-", r["at_txt"], str(r["days_ago"]))
                     for r in idle], ("Site", "Floor", "Last entry by", "When", "Days")))
    else:
        print("(none)")

    print("\nCold storage report loads, last 12 days")
    print(table([(r["day"], r["stores"], str(r["lines"])) for r in cold], ("Day", "Stores", "Lines"))
          if cold else "(none)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--idle", type=int, default=4, help="days without an entry to list a floor as idle (default 4)")
    asyncio.run(main(ap.parse_args().idle))
