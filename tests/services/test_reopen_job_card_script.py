"""scripts/reopen_job_card.py: put a completed v2 job card back to in_progress
so batches can be added again (fake connection, no database)."""
from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.modules.production.services.job_card_batch_v2 import finished_card_refusal

_SPEC = importlib.util.spec_from_file_location(
    "reopen_job_card",
    Path(__file__).resolve().parents[2] / "scripts" / "reopen_job_card.py",
)
reopen_job_card = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(reopen_job_card)

DONE_AT = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def card(**over):
    row = {
        "job_card_id": 64653081, "job_card_number": "MPG-1-P1",
        "process_name": "Roasting", "fg_sku_name": "Roasted Almonds 200g",
        "customer_name": "Acme", "plan_line_id": 555, "status": "completed",
        "start_time": datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        "end_time": DONE_AT, "total_time_min": 1620.0,
        "is_locked": False, "force_unlocked": False,
        "next_job_card_id": None, "dispatched_to_next_kg": 0,
        "deleted_at": None,
    }
    row.update(over)
    return row


class FakeTransaction:
    def __init__(self, conn):
        self.conn = conn

    async def start(self):
        self.conn.log.append("BEGIN")

    async def commit(self):
        self.conn.log.append("COMMIT")

    async def rollback(self):
        self.conn.log.append("ROLLBACK")


class FakeConn:
    def __init__(self, cards, *, shift_rows=0, batches=None, line_status=("in_progress", "in_progress")):
        self.cards = cards                    # list of card dicts
        self.shift_rows = shift_rows
        self.batches = batches or [{"status": "closed", "n": 3}]
        self._line = list(line_status)
        self.log: list = []

    def transaction(self):
        return FakeTransaction(self)

    def _find(self, sql, arg):
        key = "job_card_number" if "job_card_number = $1" in sql else "job_card_id"
        for c in self.cards:
            if c[key] == arg:
                return c
        return None

    async def fetchrow(self, sql, *args):
        self.log.append((sql, args))
        if "FROM job_card_v2" in sql and "FOR UPDATE" in sql:
            return self._find(sql, args[0])
        if sql.lstrip().startswith("UPDATE job_card_v2"):
            c = self._find("job_card_id", args[0])
            if c is None or c["status"] != "completed":
                return None
            # job_card_v2.total_time_min is NOT NULL DEFAULT 0 (017_job_card_v2.sql).
            # The UPDATE's CASE: when $2 (no shift log) the time is reset.
            reset_to = None if "THEN NULL" in sql else 0
            new_time = reset_to if args[1] else c["total_time_min"]
            if new_time is None:
                raise AssertionError('null value in column "total_time_min" violates not-null constraint')
            c["status"] = "in_progress"
            c["end_time"] = None
            c["total_time_min"] = new_time
            return {"status": c["status"], "end_time": c["end_time"],
                    "total_time_min": c["total_time_min"]}
        raise AssertionError(f"unexpected fetchrow: {sql}")

    async def fetchval(self, sql, *args):
        self.log.append((sql, args))
        if "job_card_shift_log_v2" in sql:
            return self.shift_rows > 0
        if "production_plan_line_v2" in sql:
            return self._line.pop(0) if self._line else None
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def fetch(self, sql, *args):
        self.log.append((sql, args))
        if "job_card_batch_v2" in sql:
            return self.batches
        raise AssertionError(f"unexpected fetch: {sql}")

    async def execute(self, sql, *args):
        self.log.append((sql, args))
        return "UPDATE 1"

    def sqls(self):
        return [e[0] for e in self.log if isinstance(e, tuple)]

    def writes(self):
        """Every statement that isn't a read (the plan-line refresh starts WITH)."""
        return [s for s in self.sqls() if not s.lstrip().upper().startswith("SELECT")]


def run(coro):
    return asyncio.run(coro)


def test_reopens_a_completed_card_so_anyone_can_open_a_batch():
    c = card()
    conn = FakeConn([c])
    out = run(reopen_job_card.reopen(conn, "64653081"))

    assert out["ok"] is True
    assert out["before"]["status"] == "completed"
    assert out["after"]["status"] == "in_progress"
    assert c["status"] == "in_progress" and c["end_time"] is None
    # A non-admin can now open a batch on it.
    assert finished_card_refusal(64653081, c["status"], closing=False, is_admin=False) is None


def test_resets_total_time_to_zero_when_no_shift_log_so_completing_again_recounts_it():
    c = card()
    run(reopen_job_card.reopen(FakeConn([c], shift_rows=0), "64653081"))
    # 0, not NULL: the column is NOT NULL, and Complete recounts from the
    # start when it finds 0 (use_fallback in complete_job_card).
    assert c["total_time_min"] == 0


def test_keeps_total_time_when_shift_segments_exist():
    c = card()
    run(reopen_job_card.reopen(FakeConn([c], shift_rows=2), "64653081"))
    assert c["total_time_min"] == 1620.0


def test_refreshes_the_plan_line_status():
    conn = FakeConn([card()])
    run(reopen_job_card.reopen(conn, "64653081"))
    assert any("UPDATE production_plan_line_v2" in s for s in conn.sqls())


def test_leaves_sign_offs_output_and_boxes_alone():
    conn = FakeConn([card()])
    run(reopen_job_card.reopen(conn, "64653081"))
    writes = conn.writes()
    assert len(writes) == 2, writes
    assert writes[0].lstrip().startswith("UPDATE job_card_v2")
    assert "UPDATE production_plan_line_v2" in writes[1]


@pytest.mark.parametrize("status", ["in_progress", "closed", "cancelled", "assigned"])
def test_refuses_a_card_that_is_not_completed(status):
    c = card(status=status)
    conn = FakeConn([c])
    out = run(reopen_job_card.reopen(conn, "64653081"))
    assert out["ok"] is False and out["error"] == "not_completed"
    assert status in out["message"]
    assert c["status"] == status
    assert conn.writes() == []


def test_refuses_a_missing_card():
    out = run(reopen_job_card.reopen(FakeConn([]), "64653081"))
    assert out["ok"] is False and out["error"] == "not_found"


def test_refuses_a_deleted_card():
    c = card(deleted_at=DONE_AT)
    conn = FakeConn([c])
    out = run(reopen_job_card.reopen(conn, "64653081"))
    assert out["ok"] is False and out["error"] == "deleted"
    assert c["status"] == "completed"


def test_finds_a_card_by_its_job_card_number():
    c = card()
    out = run(reopen_job_card.reopen(FakeConn([c]), "MPG-1-P1"))
    assert out["ok"] is True and c["status"] == "in_progress"


def test_warns_when_the_card_is_locked():
    out = run(reopen_job_card.reopen(FakeConn([card(is_locked=True)]), "64653081"))
    assert out["ok"] is True
    assert any("locked" in w for w in out["warnings"])


def test_no_lock_warning_when_force_unlocked():
    out = run(reopen_job_card.reopen(
        FakeConn([card(is_locked=True, force_unlocked=True)]), "64653081"))
    assert not any("locked" in w for w in out["warnings"])


def test_preview_rolls_back():
    c = card()
    conn = FakeConn([c])
    results = run(reopen_job_card.run(conn, ["64653081"], apply=False))
    assert results[0]["ok"] is True
    assert conn.log[0] == "BEGIN" and conn.log[-1] == "ROLLBACK"
    assert "COMMIT" not in conn.log


def test_apply_commits():
    conn = FakeConn([card()])
    run(reopen_job_card.run(conn, ["64653081"], apply=True))
    assert conn.log[-1] == "COMMIT" and "ROLLBACK" not in conn.log


def test_apply_rolls_back_a_refused_card():
    conn = FakeConn([card(status="closed")])
    results = run(reopen_job_card.run(conn, ["64653081"], apply=True))
    assert results[0]["ok"] is False
    assert conn.log[-1] == "ROLLBACK" and "COMMIT" not in conn.log


def test_report_shows_no_connection_details():
    conn = FakeConn([card()])
    out = run(reopen_job_card.reopen(conn, "64653081"))
    text = reopen_job_card.describe(out, applied=False)
    assert "64653081" in text and "completed" in text and "in_progress" in text
    assert "postgres" not in text.lower() and "rds" not in text.lower()
