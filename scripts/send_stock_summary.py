"""Email stock summary images to every inventory_manager and admin, plus EXTRA_RECIPIENTS.

COLD STORAGE: one image per category (Dates, Other than Dates), every cold store
in it except A-185 Cold (an A185 floor, shown in the A185 warehouse image), in
the layout of the cold storage team's summary sheet. Built from the
Savla/Rishi report that was loaded into Stock Take, because only the report
carries the group / sub group and the purchase rates behind Avg Rate and Value.

WAREHOUSES: one image per warehouse, from Stock Take's current stock (the same
figures as the Stock Take page), by floor > category. Kg only: Stock Take holds
no rates, so there is no value to show.

Run from the repo root. --dry-run renders the images and lists the recipients
without sending; --to sends only to the addresses given (a test to yourself).

    & .\\backend\\.venv\\Scripts\\python.exe .\\backend\\scripts\\send_stock_summary.py --dry-run
    & .\\backend\\.venv\\Scripts\\python.exe .\\backend\\scripts\\send_stock_summary.py --to you@candorfoods.in
    & .\\backend\\.venv\\Scripts\\python.exe .\\backend\\scripts\\send_stock_summary.py

The images and the mail are built by app/modules/stock_take/services/
stock_summary_mail.py, which the cold storage report upload on the Stock Take
page also uses (it sends this mail once the report is in).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.modules.stock_take.services import stock_summary_mail as M  # noqa: E402
from app.modules.stock_take.services.cold_report_load import ColdReportError, read_report  # noqa: E402
from app.modules.stock_take.services.latest_stock_service import fetch_stock_by_place  # noqa: E402

#: The newest Savla/Rishi report dropped in backend/, unless --report names one.
DEFAULT_REPORT = max(ROOT.glob("Savla_Rishi_Inventory_*.xlsx"), key=lambda p: p.stat().st_mtime, default=None)


def rds_dsn() -> str:
    """Whichever DATABASE_URL line in backend/.env (active or commented out) points
    at RDS, where the live stock is. The active line gets switched to Supabase for
    test work; the daily report must not follow it there."""
    env = (ROOT / ".env").read_text()
    for dsn in re.findall(r"^\s*#?\s*DATABASE_URL=(postgresql://\S+)", env, re.M):
        if "rds.amazonaws.com" in dsn.split("@", 1)[-1]:
            return dsn
    sys.exit("no DATABASE_URL line in backend/.env points at RDS")


async def main(a) -> None:
    settings = Settings()
    dsn = rds_dsn()
    print(f"database: {dsn.split('@', 1)[-1].split('/', 1)[0]}")

    if not a.report:
        sys.exit("no Savla_Rishi_Inventory_*.xlsx in backend/ - pass --report")
    print(f"cold report: {Path(a.report).name}")
    try:
        report = read_report(Path(a.report))
    except ColdReportError as exc:
        sys.exit(exc.message)
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction(readonly=True):
            stock, _ = await fetch_stock_by_place(conn)
            people = await M.recipients(conn)
    finally:
        await conn.close()
    now = datetime.now(M.IST)
    s = M.compose(report, stock, people, now=now)

    out = Path(a.out or tempfile.gettempdir()) / f"stock_summary_{now:%Y%m%d_%H%M}"
    out.mkdir(parents=True, exist_ok=True)
    for name, png in s.images:
        (out / f"{name}.png").write_bytes(png)
    print(f"\nimages ({len(s.images)}) in {out}:")
    for t in s.tables:
        print(f"  {t['name'] + '.png':<34} {t['rows']:>3} rows  {M.inr(t['kg']):>12} kg"
              + (f"  Rs {M.inr(t['value'])}" if t["value"] else ""))

    to = a.to or s.to
    print("\nrecipients:" if not a.to else "\nrecipients (--to):")
    for p in people:
        mark = "" if p["email"] else "  <- no email, skipped"
        print(f"  {p['name']:<28} {', '.join(p['roles']):<26} {p['email'] or '-'}{mark}")
    role_emails = {p["email"].lower() for p in people if p["email"]}
    for e in M.EXTRA_RECIPIENTS:
        if e.lower() not in role_emails:
            print(f"  {'':<28} {'(always included)':<26} {e}")
    if a.to:
        print("  sending only to: " + ", ".join(a.to))
    if not to:
        sys.exit("no recipient has an email address")

    if a.dry_run:
        print(f"\nDRY RUN - nothing sent. Subject would be: {s.subject}")
        return
    if not settings.SMTP_HOST.strip():
        sys.exit("SMTP_HOST is not set in backend/.env")
    M.send(settings, to, s.subject, s.plain, s.html, s.images)
    print(f"\nSENT to {len(to)}: {', '.join(to)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="render and list recipients, send nothing")
    ap.add_argument("--to", nargs="+", help="send only to these addresses")
    ap.add_argument("--report", default=str(DEFAULT_REPORT) if DEFAULT_REPORT else None,
                    help="the Savla/Rishi report xlsx (default: the newest one in backend/)")
    ap.add_argument("--out", help="folder for the images (default: your temp folder)")
    asyncio.run(main(ap.parse_args()))
