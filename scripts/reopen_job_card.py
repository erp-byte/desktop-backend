"""Reopen a completed job card so new batches can be added (completed -> in_progress).

A completed card refuses a new batch for everyone but an admin. This puts the
card back to in_progress, so the floor can open, fill and complete more batches
on it, and then press Complete again.

What it changes, on job_card_v2 only:
    status          completed -> in_progress
    end_time        cleared (Complete stamps it again)
    total_time_min  reset to 0 when the card has no shift log (the column is
                    NOT NULL), so completing it again counts the time from the
                    start; kept when it comes from the shift log
and it brings the plan line's status up to date (it stays in progress).

What it leaves alone: batches, outputs, accounting, sign-offs, and what was
already sent on to the next stage and its SFG boxes. When a new batch is
completed only what is left to send goes on, and completing the card again does
the same, so nothing is sent twice.

It only reopens a card that is completed (not closed, cancelled or deleted).
Without --apply it shows what it would do and ROLLS BACK: nothing is saved.

    cd ~/backend
    venv/bin/python scripts/reopen_job_card.py 64653081            # preview
    venv/bin/python scripts/reopen_job_card.py 64653081 --apply    # save

The job card can be given by its id (8 digits) or its job card number, and
more than one can be given; each is reopened on its own.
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
from app.modules.production.services.job_card_v2 import refresh_plan_line_status  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))

_CARD_COLS = """job_card_id, job_card_number, process_name, fg_sku_name, customer_name,
                plan_line_id, status, start_time, end_time, total_time_min,
                is_locked, force_unlocked, next_job_card_id, dispatched_to_next_kg,
                deleted_at"""

CARD_BY_ID_SQL = f"SELECT {_CARD_COLS} FROM job_card_v2 WHERE job_card_id = $1 FOR UPDATE"
CARD_BY_NUMBER_SQL = f"SELECT {_CARD_COLS} FROM job_card_v2 WHERE job_card_number = $1 FOR UPDATE"

BATCHES_SQL = """
    SELECT status, COUNT(*) AS n
      FROM job_card_batch_v2
     WHERE job_card_id = $1
     GROUP BY status
     ORDER BY status
"""

HAS_SHIFT_LOG_SQL = "SELECT EXISTS (SELECT 1 FROM job_card_shift_log_v2 WHERE job_card_id = $1)"

LINE_STATUS_SQL = "SELECT status FROM production_plan_line_v2 WHERE plan_line_id = $1"

REOPEN_SQL = """UPDATE job_card_v2
   SET status         = 'in_progress',
       end_time       = NULL,
       total_time_min = CASE WHEN $2::bool THEN 0 ELSE total_time_min END
 WHERE job_card_id = $1
   AND status = 'completed'
RETURNING status, end_time, total_time_min
"""


async def _load_card(conn, ref: str):
    ref = ref.strip()
    row = None
    if ref.isdigit():
        row = await conn.fetchrow(CARD_BY_ID_SQL, int(ref))
    if row is None:
        row = await conn.fetchrow(CARD_BY_NUMBER_SQL, ref)
    return row


async def _line_status(conn, plan_line_id):
    if plan_line_id is None:
        return None
    return await conn.fetchval(LINE_STATUS_SQL, plan_line_id)


async def reopen(conn, ref: str) -> dict:
    """Reopen one card inside the caller's transaction. Returns
    {"ok": True, ...before/after...} or {"ok": False, "error", "message"}."""
    row = await _load_card(conn, ref)
    if row is None:
        return {"ok": False, "ref": ref, "error": "not_found",
                "message": f"No job card with id or number {ref!r}."}
    c = dict(row)
    if c["deleted_at"] is not None:
        return {"ok": False, "ref": ref, "error": "deleted", "card": c,
                "message": f"Job card {c['job_card_id']} was deleted; it can't be reopened."}
    if c["status"] != "completed":
        hint = (" It is already in progress, so batches can be added now."
                if c["status"] == "in_progress" else "")
        return {"ok": False, "ref": ref, "error": "not_completed", "card": c,
                "message": (f"Job card {c['job_card_id']} is {c['status']}, not completed; "
                            f"only a completed card is reopened.{hint}")}

    jcid = c["job_card_id"]
    batches = {b["status"]: int(b["n"]) for b in await conn.fetch(BATCHES_SQL, jcid)}
    has_shift_log = bool(await conn.fetchval(HAS_SHIFT_LOG_SQL, jcid))
    line_before = await _line_status(conn, c["plan_line_id"])

    after = await conn.fetchrow(REOPEN_SQL, jcid, not has_shift_log)
    if after is None:  # changed under us; FOR UPDATE makes this unlikely
        return {"ok": False, "ref": ref, "error": "not_completed", "card": c,
                "message": f"Job card {jcid} is no longer completed; nothing changed."}
    await refresh_plan_line_status(conn, jcid)
    line_after = await _line_status(conn, c["plan_line_id"])

    warnings, notes = [], []
    if c["is_locked"] and not c["force_unlocked"]:
        warnings.append("The card is locked, so opening a batch will still be refused "
                        "until it is force-unlocked.")
    if batches.get("open"):
        notes.append(f"It already has {batches['open']} open batch(es).")
    sent = float(c["dispatched_to_next_kg"] or 0)
    if sent > 0:
        nxt = f" (job card {c['next_job_card_id']})" if c["next_job_card_id"] else ""
        notes.append(f"{sent:,.3f} kg was already sent on to the next stage{nxt}; that stays. "
                     "A new batch's output goes on when that batch is completed.")

    return {
        "ok": True, "ref": ref, "card": c,
        "before": {"status": c["status"], "end_time": c["end_time"],
                   "total_time_min": c["total_time_min"], "line_status": line_before},
        "after": {"status": after["status"], "end_time": after["end_time"],
                  "total_time_min": after["total_time_min"], "line_status": line_after},
        "has_shift_log": has_shift_log, "batches": batches,
        "warnings": warnings, "notes": notes,
    }


async def run(conn, refs: list[str], *, apply: bool) -> list[dict]:
    """Each card in its own transaction: saved only with apply and when it was
    reopened, rolled back otherwise."""
    results = []
    for ref in refs:
        tr = conn.transaction()
        await tr.start()
        try:
            out = await reopen(conn, ref)
        except BaseException:
            await tr.rollback()
            raise
        if out["ok"] and apply:
            await tr.commit()
        else:
            await tr.rollback()
        results.append(out)
    return results


def _when(ts) -> str:
    return ts.astimezone(IST).strftime("%d %b %Y %H:%M IST") if ts else "-"


def _minutes(v) -> str:
    return "-" if v is None else f"{float(v):,.0f} min"


def describe(out: dict, *, applied: bool) -> str:
    if not out["ok"]:
        return f"Job card {out['ref']}: {out['message']} Nothing changed."
    c, b, a = out["card"], out["before"], out["after"]
    head = " · ".join(str(x) for x in (c["process_name"], c["fg_sku_name"], c["customer_name"]) if x)
    time_after = ("kept (from the shift log)" if out["has_shift_log"]
                  else "0 (counted again from the start when it is completed again)")
    lines = [
        f"Job card {c['job_card_id']} ({c['job_card_number']}) · {head}",
        f"  status         {b['status']} -> {a['status']}",
        f"  completed at   {_when(b['end_time'])} -> cleared",
        f"  total time     {_minutes(b['total_time_min'])} -> {time_after}",
        "  batches        " + (", ".join(f"{k} {v}" for k, v in out["batches"].items()) or "none"),
    ]
    if c["plan_line_id"] is not None:
        lines.append(f"  plan line      {c['plan_line_id']}: {b['line_status']} -> {a['line_status']}")
    lines += [f"  WARNING: {w}" for w in out["warnings"]]
    lines += [f"  note: {n}" for n in out["notes"]]
    if applied:
        lines.append("  SAVED. New batches can be opened; press Complete on the card again "
                     "when they are done.")
    else:
        lines.append("  PREVIEW only: nothing was saved. Run again with --apply to save.")
    return "\n".join(lines)


async def main(refs: list[str], apply: bool) -> int:
    conn = await asyncpg.connect(Settings().DATABASE_URL)
    try:
        results = await run(conn, refs, apply=apply)
    finally:
        await conn.close()
    for out in results:
        print(describe(out, applied=apply and out["ok"]))
        print()
    return 0 if all(o["ok"] for o in results) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Reopen completed job cards (completed -> in_progress).")
    ap.add_argument("job_cards", nargs="+", help="job card id (8 digits) or job card number")
    ap.add_argument("--apply", action="store_true", help="save; without it nothing is saved")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.job_cards, args.apply)))
