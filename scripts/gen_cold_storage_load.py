"""Turn a Savla/Rishi cold storage report into a Stock Take load script.

    & .\\backend\\.venv\\Scripts\\python.exe .\\backend\\scripts\\gen_cold_storage_load.py "<report.xlsx>"

Writes backend/docs/<report day>-cold-storage-opening-stock.sql, which
apply_cold_storage_report.py then dry-runs and applies on RDS. Nothing here writes
to the database; it reads the article catalogue (all_sku) and the article names
earlier loads used, in a READ ONLY transaction.

THE MAPPING (unchanged since the first load, COLD0913):
  * the count day is the report's "Report Date" (its opening stock); entry_id is
    COLD<mmdd> of that day;
  * item_name = the Tally Name as its all_sku article, spelled exactly as earlier
    loads spelled it, so each day's count replaces the last one line for line;
    category / sub category / type come from all_sku; a few Tally Names with no
    article of their own are aliased (ALIASES);
  * warehouse = Unit, floor_name = Storage Location (trimmed); quantity = cartons,
    unit_uom = kg per box, total_weight = kg;
  * Off Grade/Rejection only for OFF-GRADE DATES and -Rej / Burned / Off-grade
    sub groups; everything else Fresh Stock;
  * A-185 Cold is left out (counted on the floor app as A185 / A185 Cold), and so
    are 0 kg lines: the script's step 2 zeroes any article still showing stock
    that the report no longer holds.
A Tally Name that matches no article, or an article the catalogue holds twice
with different categories, stops the run: map it in ALIASES first.

The mapping itself lives in app/modules/stock_take/services/cold_report_load.py,
shared with the upload on the Stock Take page (inventory managers and admins),
which is now the usual way in: it previews, loads and sends the stock summary
mail. This script stays for loading by hand.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.modules.stock_take.services import cold_report_load as L  # noqa: E402
from app.modules.stock_take.services.cold_report_load import (  # noqa: E402,F401  (re-exported)
    ALIASES, OFF_GRADE, PLACES, SKIP_UNITS, lit, norm, q)

ENTERED_BY = L.DEFAULT_ENTERED_BY


def rds_dsn() -> str:
    """Whichever DATABASE_URL line in backend/.env (active or commented out) points at RDS."""
    env = (ROOT / '.env').read_text()
    for dsn in re.findall(r'^\s*#?\s*DATABASE_URL=(postgresql://\S+)', env, re.M):
        if 'rds.amazonaws.com' in dsn.split('@', 1)[-1]:
            return dsn
    sys.exit('no DATABASE_URL line in backend/.env points at RDS')


async def read_catalogue() -> tuple[list[dict], dict[str, str]]:
    """all_sku, and earlier loads' article names keyed by their normalised form."""
    conn = await asyncpg.connect(rds_dsn())
    try:
        async with conn.transaction(readonly=True):
            return await L.read_catalogue(conn)
    finally:
        await conn.close()


def build(xlsx: Path, sku: list[dict], earlier: dict[str, str]) -> tuple[Path, str, dict]:
    try:
        sql, summary = L.build(L.read_report(xlsx), sku, earlier, entered_by=ENTERED_BY)
    except L.ColdReportError as exc:
        lines = (exc.details or {}).get('lines') if isinstance(exc.details, dict) else None
        if lines:
            sys.exit('cannot map these report lines (sheet row, Tally Name):\n  '
                     + '\n  '.join(f"{l['row']}: {l['problem']}" for l in lines))
        sys.exit(f'{exc.message} {exc.details or ""}'.strip())
    return ROOT / 'docs' / f"{summary['day']:%Y-%m-%d}-cold-storage-opening-stock.sql", sql, summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('report', help='the Savla/Rishi report xlsx')
    ap.add_argument('--out', help='write the SQL here instead of backend/docs/')
    a = ap.parse_args()
    sku, earlier = asyncio.run(read_catalogue())
    out, sql, s = build(Path(a.report), sku, earlier)
    out = Path(a.out) if a.out else out
    out.write_text(sql, encoding='utf-8', newline='\n')
    print(f"{s['entry_id']}  opening stock {s['day']:%d %b %Y} (as on {s['as_on']}), sheet {s['sheet']!r}")
    print(f"report total {s['all_kg']:,.2f} kg = loaded {s['kg']:,.2f} kg ({s['lines']} lines)"
          f" + A-185 Cold {s['skipped_kg']:,.2f} kg ({s['skipped']} lines); {s['zero']} lines at 0 kg")
    for (w, f), (n, kg) in sorted(s['places'].items()):
        print(f"  {w:<7} {f:<11} {n:>4} lines  {kg:>12,.2f} kg")
    for u in s['unknown_places']:
        print(f"  NOT LOADED: {u['unit']} @ {u['location'] or '(blank)'}: {u['lines']} lines, {u['kg']:,.2f} kg"
              f" - a store Stock Take does not have (sheet rows {u['rows']})")
    print(f"off grade: {s['off_grade']}")
    print(f"written: {out}")


if __name__ == '__main__':
    main()
