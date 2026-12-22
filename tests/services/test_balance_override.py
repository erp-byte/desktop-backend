"""A mismatch in the accounting no longer stops a job card (21 Dec 2026).

Before (agreed 2026-10-23): a batch could not be closed and a job card could
not be completed while its figures were off by more than the BOM's tolerance x
the batch's input; an admin or a floor manager could do it anyway with a typed
reason, recorded as a 'deviation' remark.

Now (user's decision, 21 Dec 2026):
  * a job card completes whether or not its accounting tallies; no reason is
    asked for, no remark is written, and it is not stamped as force-closed;
  * a card with no accounting row still gets one derived from what was saved,
    and completes even when that can't be derived;
  * an open batch still blocks completion, and an open shift is still ended;
  * the 'deviation' remark writer stays: the boxes code uses it.

Closing one batch is covered in test_close_dispatch_limits.py, and the Save
Output route in test_output_completes_batch.py.

Services and the database are faked.
"""
from __future__ import annotations

import inspect

import pytest

from app.modules.production.services import balance_override as bo
from app.modules.production.services import jc_accounting_v2 as acct_svc
from app.modules.production.services import job_card_batch_v2 as batch_svc
from app.modules.production.services import job_card_v2 as jc_svc
from app.modules.production.services.job_card_v2 import complete_job_card

JC = 5101


class _CompleteConn:
    """Answers complete_job_card's reads; records its writes."""

    def __init__(self, *, has_accounting=True, open_shift_ids=(), open_batch=None):
        self.has_accounting = has_accounting
        self.open_shift_ids = list(open_shift_ids)
        self.open_batch = open_batch
        self.stopped_shifts: list[int] = []
        self.update_args = None
        self.remarks: list[tuple] = []
        self.sql: list[str] = []

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        if "FROM job_card_shift_log_v2" in sql and "end_at IS NULL" in sql:
            return [{"log_id": i} for i in self.open_shift_ids if i not in self.stopped_shifts]
        return []

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        if "SELECT status, start_time, total_time_min" in sql:
            return {"status": "in_progress", "start_time": None, "total_time_min": None}
        if "FROM job_card_shift_log_v2 WHERE log_id" in sql:
            return {"job_card_id": JC, "end_at": None}
        if "UPDATE job_card_shift_log_v2" in sql:
            self.stopped_shifts.append(args[0])
            self.shift_notes_arg = args[2]
            return {"log_id": args[0], "job_card_id": JC}
        if "FROM   job_card_batch_v2" in sql and "status = 'open'" in sql:
            return self.open_batch
        if sql.lstrip().startswith("UPDATE job_card_v2"):
            self.update_args = args
            return {"status": "completed", "end_time": None, "total_time_min": 30, "force_closed": args[2]}
        if "INSERT INTO job_card_remarks_v2" in sql:
            self.remarks.append(args)
            return {"remark_id": args[0]}
        return None

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        if "FROM job_card_accounting_v2" in sql and "EXISTS" in sql:
            return self.has_accounting
        if "SUM(" in sql and "job_card_shift_log_v2" in sql:
            return 30
        if "SELECT total_time_min FROM job_card_v2" in sql:
            return 30
        return None

    async def execute(self, sql, *args):
        self.sql.append(sql)
        return "UPDATE 1"

    # complete_job_card runs inside the route's transaction; the remark insert
    # (insert_with_pk_retry) checks for it and opens a savepoint.
    def is_in_transaction(self):
        return True

    def transaction(self):
        class _Tx:
            async def __aenter__(_s): return None
            async def __aexit__(_s, *exc): return False
        return _Tx()


@pytest.fixture
def quiet_tail(monkeypatch):
    """What runs after the card is marked completed (send-on, SFG boxes) is not
    what these tests are about."""
    from app.modules.production.services import sfg_box_service

    async def _sent_on(conn, job_card_id, **kw):
        return {"unlocked_job_card_ids": []}

    async def _noop(conn, job_card_id):
        return None

    monkeypatch.setattr(jc_svc, "send_on_remaining_output", _sent_on)
    monkeypatch.setattr(sfg_box_service, "sync_dispatched_boxes", _noop)
    monkeypatch.setattr(sfg_box_service, "consume_received_boxes", _noop)


# ── complete_job_card: the accounting is not a gate ─────────────────────────
@pytest.mark.asyncio
async def test_a_card_completes_without_its_balance_being_read(quiet_tail):
    """Whatever is_balanced says on the accounting rows, the card completes:
    the verdict is not even read."""
    conn = _CompleteConn()
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert out["completed"] is True and out["status"] == "completed"
    assert not [s for s in conn.sql if "is_balanced" in s]
    assert not [s for s in conn.sql if "allowed_balance_tolerance_pct" in s]


@pytest.mark.asyncio
async def test_completing_a_mismatched_card_asks_for_nothing_and_stamps_nothing(quiet_tail):
    conn = _CompleteConn()
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert "error" not in out
    assert conn.update_args[2] is False      # not force-closed
    assert conn.update_args[3] is None       # no amendment id
    assert conn.update_args[4] is None       # nobody recorded as forcing it
    assert conn.remarks == []                # and no 'deviation' remark


def test_the_override_arguments_are_gone():
    """A caller still passing the old override arguments must fail loudly in
    tests rather than silently mean nothing."""
    params = inspect.signature(complete_job_card).parameters
    assert "override_allowed" not in params and "override_reason" not in params
    close_params = inspect.signature(batch_svc.close_batch).parameters
    assert "allow_unbalanced" not in close_params and "override_reason" not in close_params


@pytest.mark.asyncio
async def test_a_card_with_no_accounting_gets_a_summary_derived_then_completes(quiet_tail, monkeypatch):
    saved: list[dict] = []

    async def _derive(conn, job_card_id):
        return {"output_qty": 149.8}

    async def _save(conn, *, job_card_id, payload, saved_by=None):
        saved.append({"job_card_id": job_card_id, "payload": payload, "saved_by": saved_by})
        return {"saved": True}

    monkeypatch.setattr(jc_svc, "_derive_accounting_payload", _derive)
    monkeypatch.setattr(acct_svc, "save_accounting", _save)
    conn = _CompleteConn(has_accounting=False)
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert out["completed"] is True
    assert saved == [{"job_card_id": JC, "payload": {"output_qty": 149.8}, "saved_by": "Raju Paikrao"}]


@pytest.mark.asyncio
async def test_a_summary_that_cannot_be_derived_does_not_stop_the_card(quiet_tail, monkeypatch):
    async def _derive(conn, job_card_id):
        return {}

    async def _save(conn, *, job_card_id, payload, saved_by=None):
        return {"error": "locked", "message": "Job card is locked"}

    monkeypatch.setattr(jc_svc, "_derive_accounting_payload", _derive)
    monkeypatch.setattr(acct_svc, "save_accounting", _save)
    conn = _CompleteConn(has_accounting=False)
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert out["completed"] is True


@pytest.mark.asyncio
async def test_a_saved_summary_is_not_derived_again(quiet_tail, monkeypatch):
    async def _must_not_run(*a, **kw):
        raise AssertionError("the saved accounting must be left as it is")

    monkeypatch.setattr(jc_svc, "_derive_accounting_payload", _must_not_run)
    monkeypatch.setattr(acct_svc, "save_accounting", _must_not_run)
    out = await complete_job_card(_CompleteConn(), job_card_id=JC, completed_by="Raju Paikrao")
    assert out["completed"] is True


# ── what still stops a completion ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_an_open_batch_still_blocks(quiet_tail):
    conn = _CompleteConn(open_batch={"batch_id": 9, "batch_number": 3, "batch_date": None})
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert out["error"] == "open_batch" and out["batch_number"] == 3
    assert conn.update_args is None


@pytest.mark.asyncio
async def test_an_open_shift_is_ended_instead_of_blocking(quiet_tail):
    conn = _CompleteConn(open_shift_ids=[41])
    out = await complete_job_card(conn, job_card_id=JC, completed_by="Raju Paikrao")
    assert out["completed"] is True
    assert conn.stopped_shifts == [41]
    # stop_shift REPLACES the segment's notes when given any (COALESCE($3, notes)),
    # so ending it must pass none — the operator's own notes stay.
    assert conn.shift_notes_arg is None


# ── the remark writer the boxes code still uses ─────────────────────────────
@pytest.mark.asyncio
async def test_the_deviation_remark_writer_is_kept():
    conn = _CompleteConn()
    await bo.record_override_remark(conn, job_card_id=JC, recorded_by="Raju Paikrao",
                                    content="Batch 2's FG was raised to its boxes.")
    (remark,) = conn.remarks
    assert remark[1] == JC and remark[2] == "deviation"
    assert remark[3] == "Batch 2's FG was raised to its boxes." and remark[4] == "Raju Paikrao"


def test_nothing_is_left_of_the_override_rules():
    for gone in ("can_override_balance", "batch_balance_check", "clean_reason",
                 "override_remark", "unbalanced_message", "allowed_difference_kg"):
        assert not hasattr(bo, gone), gone
