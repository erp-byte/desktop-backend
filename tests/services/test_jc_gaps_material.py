"""Job card gaps closed on 2026-12-17 (the process-flow board's list).

- RM box scans now move the indent's issued qty and status.
- START needs the material received; a box arriving marks it.
- The Create-WIP checklist is kept on the card.
- Stop / force unlock: only the production head acts directly; an approved
  request does the stop / unlock in the approval itself.
- A QC PASS with no findings is saved.
- New SQL (plan line status, SFG box status, migration 150) parses.

No database: fake connections only. Run with
DATABASE_URL=postgresql://nobody@127.0.0.1:1/none.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pglast
import pytest
from fastapi import HTTPException

from app.modules.production import router as PR
from app.modules.production import router_amendments as RA
from app.modules.production.services import amendments_v2 as amd
from app.modules.production.services import box_scan_service as bss
from app.modules.production.services import jc_annexures_v2 as annex
from app.modules.production.services import jc_bom_changes
from app.modules.production.services import job_card_v2 as jcv2
from app.modules.production.services import roles
from app.modules.production.services import sfg_box_service as sfg
from app.modules.production.services.refusals import ServiceRefusal

CARD = 48123456


def run(coro):
    return asyncio.run(coro)


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class _Ctx:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


# ── indent issued qty follows the boxes ─────────────────────────────────────

class _IndentConn:
    def __init__(self, scans, rm_rows, pm_rows=(), po_box_kg=0.0):
        self.scans, self.rm_rows, self.pm_rows = scans, list(rm_rows), list(pm_rows)
        self.po_box_kg = po_box_kg
        self.po_box_asked: list[list[str]] = []
        self.updates: list[tuple] = []

    async def fetch(self, sql, *args):
        s = _norm(sql)
        if "FROM jc_box_scan" in s:
            return self.scans
        if "FROM job_card_rm_indent_v2" in s:
            return self.rm_rows
        if "FROM job_card_pm_indent_v2" in s:
            return self.pm_rows
        raise AssertionError(f"unexpected fetch: {s}")

    async def fetchval(self, sql, *args):
        assert "FROM po_box" in _norm(sql)
        self.po_box_asked.append(list(args[0]))
        return self.po_box_kg

    async def execute(self, sql, *args):
        s = _norm(sql)
        assert s.startswith("UPDATE job_card_") and "SET issued_qty = $2, status = $3" in s
        self.updates.append((s.split()[1], *args))
        return "UPDATE 1"


def _row(indent_id, name, uom, gross, issued=0, boxes=None):
    return {"indent_id": indent_id, "material_sku_name": name, "uom": uom,
            "gross_qty": gross, "issued_qty": issued, "scanned_box_ids": boxes}


@pytest.mark.parametrize("issued,gross,status", [
    (0, 10, "pending"), (4, 10, "partial"), (9.9996, 10, "fulfilled"),
    (12, 10, "fulfilled"), (0.5, 0, "partial"),
])
def test_indent_status_follows_the_qty(issued, gross, status):
    assert bss.indent_status(issued, gross) == status


def test_scanned_boxes_set_the_issued_qty_on_matching_kg_and_gram_rows():
    conn = _IndentConn(
        scans=[{"box_id": "B1", "sfg_box_id": None, "article": "Pumpkin  Seed", "net_weight": 10},
               {"box_id": "B2", "sfg_box_id": None, "article": "pumpkin seed", "net_weight": 5}],
        rm_rows=[_row(1, "PUMPKIN SEED", "KGS", 20, boxes=["B1", "X9"]),   # + receive box X9
                 _row(2, "Pumpkin Seed", "NOS", 100),                      # count unit: left alone
                 _row(3, "Pumpkin Seed", "gms", 15000),                    # grams
                 _row(4, "Salt", "KG", 2)],                                # nothing scanned, already 0
        po_box_kg=3.0,
    )
    changed = run(bss.refresh_indent_issued(conn, CARD))
    assert conn.po_box_asked == [["X9"]]          # B1 is a scan, so not counted twice
    assert conn.updates == [
        ("job_card_rm_indent_v2", 1, 18.0, "partial"),
        ("job_card_rm_indent_v2", 3, 15000.0, "fulfilled"),
    ]
    assert [c["indent_id"] for c in changed] == [1, 3]


def test_a_row_whose_qty_has_not_moved_is_not_rewritten():
    """A row someone marked fulfilled by hand keeps its status until a box
    changes its qty."""
    conn = _IndentConn(
        scans=[{"box_id": "B1", "sfg_box_id": None, "article": "Oats", "net_weight": 7}],
        rm_rows=[_row(1, "Oats", "KGS", 50, issued=7)],
    )
    assert run(bss.refresh_indent_issued(conn, CARD)) == []
    assert conn.updates == []


def test_taking_the_last_box_off_puts_the_row_back_to_pending():
    conn = _IndentConn(scans=[], rm_rows=[_row(1, "Oats", "KGS", 50, issued=7)])
    run(bss.refresh_indent_issued(conn, CARD))
    assert conn.updates == [("job_card_rm_indent_v2", 1, 0.0, "pending")]


def test_pm_indent_rows_are_counted_too():
    conn = _IndentConn(
        scans=[{"box_id": None, "sfg_box_id": "S1", "article": "Laminate Roll", "net_weight": 4}],
        rm_rows=[], pm_rows=[_row(9, "Laminate Roll", "KGS", 4)],
    )
    run(bss.refresh_indent_issued(conn, CARD))
    assert conn.updates == [("job_card_pm_indent_v2", 9, 4.0, "fulfilled")]


def test_a_box_arriving_refreshes_the_indent_then_marks_material_received(monkeypatch):
    calls = []

    async def refresh(conn, jid):
        calls.append(("refresh", jid))
        return []

    async def received(conn, jid):
        calls.append(("received", jid))
        return True
    monkeypatch.setattr(bss, "refresh_indent_issued", refresh)
    monkeypatch.setattr(jcv2, "mark_material_received", received)

    class _Conn:
        def transaction(self):
            calls.append(("tx",))
            return _Ctx(None)

    run(bss.after_box_change(_Conn(), CARD, arrived=True, in_transaction=False))
    assert calls == [("tx",), ("refresh", CARD), ("received", CARD)]
    calls.clear()
    run(bss.after_box_change(_Conn(), CARD, arrived=False))
    assert calls == [("refresh", CARD)]            # taking a box off marks nothing


# ── material received / START ──────────────────────────────────────────────

class _ExecConn:
    def __init__(self, result="UPDATE 1"):
        self.result, self.sql = result, []

    async def execute(self, sql, *args):
        self.sql.append((_norm(sql), args))
        return self.result


def test_material_received_moves_only_an_unlocked_or_assigned_card():
    conn = _ExecConn("UPDATE 1")
    assert run(jcv2.mark_material_received(conn, CARD)) is True
    sql, args = conn.sql[0]
    assert "SET status = 'material_received'" in sql
    assert "status IN ('unlocked', 'assigned')" in sql
    assert "COALESCE(is_locked, FALSE) = FALSE" in sql
    assert args == (CARD,)
    assert run(jcv2.mark_material_received(_ExecConn("UPDATE 0"), CARD)) is False


@pytest.mark.parametrize("status", ["unlocked", "assigned"])
def test_start_is_refused_until_the_material_is_received(monkeypatch, status):
    async def not_locked(conn, jid):
        return None
    monkeypatch.setattr(jcv2, "assert_not_locked", not_locked)

    class _Conn:
        async def fetchrow(self, sql, *args):
            assert "SELECT status, start_time FROM job_card_v2" in _norm(sql)
            return {"status": status, "start_time": None}

        async def execute(self, *a):
            raise AssertionError("a refused START must write nothing")

    res = run(jcv2.start_job_card(_Conn(), job_card_id=CARD))
    assert res["error"] == "material_not_received"
    assert "Material received" in res["message"]


def test_the_start_route_answers_409_for_material_not_received(monkeypatch):
    async def refuse(conn, **kw):
        return {"error": "material_not_received", "message": "Mark the material received"}

    async def in_scope(conn, **kw):
        return None
    monkeypatch.setattr(jcv2, "start_job_card", refuse)
    monkeypatch.setattr(PR, "_assert_jc_writable_by_user", in_scope)
    async def not_waiting(sql, *args):
        return None  # the projection wait probe: this card's order has an SO
    conn = SimpleNamespace(transaction=lambda: _Ctx(None), fetchrow=not_waiting)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        db_pool=SimpleNamespace(acquire=lambda: _Ctx(conn)))))
    user = SimpleNamespace(full_name="Floor F", phone=None, is_admin=False)
    with pytest.raises(HTTPException) as e:
        run(PR.start_jc_v2(req, CARD, user=user))
    assert e.value.status_code == 409
    assert e.value.detail["error"] == "material_not_received"


# ── Create-WIP checklist ───────────────────────────────────────────────────

def test_the_checklist_records_who_ticked_and_drops_an_untick():
    merged = jcv2.merge_wip_checklist(
        '{"101": {"by": "A", "at": "t0"}, "102": {"by": "A", "at": "t0"}}',
        {102: False, 103: True}, actor="B", at="t1")
    assert merged == {"101": {"by": "A", "at": "t0"}, "103": {"by": "B", "at": "t1"}}
    assert jcv2.merge_wip_checklist("not json", {5: True}, actor=None, at="t") == \
        {"5": {"by": None, "at": "t"}}
    assert jcv2.merge_wip_checklist(None, {5: False}, actor="x", at="t") == {}


class _ChecklistConn:
    def __init__(self, row):
        self.row, self.saved = row, None

    async def fetchrow(self, sql, *args):
        assert "FOR UPDATE" in sql
        return self.row

    async def execute(self, sql, *args):
        assert "SET wip_checklist = $2::jsonb" in sql
        self.saved = json.loads(args[1])
        return "UPDATE 1"


def test_saving_the_checklist_keeps_it_on_the_card():
    conn = _ChecklistConn({"status": "in_progress", "wip_checklist": {"7": {"by": "A", "at": "t"}}})
    res = run(jcv2.save_wip_checklist(conn, job_card_id=CARD, ticks={8: True}, actor="Floor F"))
    assert res["saved"] is True
    assert set(conn.saved) == {"7", "8"} and conn.saved["8"]["by"] == "Floor F"


@pytest.mark.parametrize("ticks,row,error", [
    ({}, None, "nothing_to_save"),
    ({i: True for i in range(jcv2.WIP_CHECKLIST_MAX_ITEMS + 1)}, None, "too_many_items"),
    ({1: True}, None, "job_card_not_found"),
    ({1: True}, {"status": "closed", "wip_checklist": None}, "invalid_status"),
    ({1: True}, {"status": "cancelled", "wip_checklist": None}, "invalid_status"),
])
def test_the_checklist_refusals(ticks, row, error):
    conn = _ChecklistConn(row)
    assert run(jcv2.save_wip_checklist(conn, job_card_id=CARD, ticks=ticks, actor="x"))["error"] == error
    assert conn.saved is None


# ── production head: stop / force unlock ───────────────────────────────────

def _amendment(rt, jid=CARD, reason="Previous stage short"):
    return {"request_id": 5551, "request_type": rt, "job_card_id": jid,
            "payload_jsonb": {"reason": reason}, "reason": None}


def test_an_approved_force_unlock_request_unlocks_the_card(monkeypatch):
    seen = {}

    async def unlock(conn, **kw):
        seen.update(kw)
        return {"force_unlocked": True}
    monkeypatch.setattr(jcv2, "force_unlock", unlock)
    res = run(amd._apply_amendment(None, _amendment("force_unlock"), checker_name="Head H"))
    assert res == {"applied": True, "force_unlocked": True, "job_card_id": CARD,
                   "unlocked_job_card_ids": [CARD]}
    assert seen == {"job_card_id": CARD, "authority": "Head H",
                    "reason": "Previous stage short (request #5551)"}


def test_a_card_already_unlocked_needs_nothing_more(monkeypatch):
    async def unlock(conn, **kw):
        return {"error": "not_locked"}
    monkeypatch.setattr(jcv2, "force_unlock", unlock)
    res = run(amd._apply_amendment(None, _amendment("force_unlock"), checker_name="Head H"))
    assert res["applied"] is True and res["noop_reason"] == "already_unlocked"
    assert "unlocked_job_card_ids" not in res


def test_an_unlock_that_fails_comes_back_as_an_error(monkeypatch):
    async def unlock(conn, **kw):
        return {"error": "job_card_not_found"}
    monkeypatch.setattr(jcv2, "force_unlock", unlock)
    assert run(amd._apply_amendment(None, _amendment("force_unlock")))["error"] == "job_card_not_found"


def test_an_approved_stop_request_stops_the_card(monkeypatch):
    order = []

    async def lock_line(conn, jid):
        order.append(("lock", jid))

    async def stop(conn, **kw):
        order.append(("stop", kw))
        return {"stopped": True, "unlocked_job_card_id": 48123457}
    monkeypatch.setattr(jc_bom_changes, "lock_line_for_card", lock_line)
    monkeypatch.setattr(jcv2, "stop_job_card", stop)
    res = run(amd._apply_amendment(None, _amendment("stop_process", reason="Machine down"),
                                   checker_name="Head H"))
    assert res == {"applied": True, "stopped": True, "job_card_id": CARD,
                   "unlocked_job_card_ids": [48123457]}
    assert order[0] == ("lock", CARD)
    assert order[1][1] == {"job_card_id": CARD, "reason": "Machine down (request #5551)",
                           "stopped_by": "Head H", "request_id": 5551}


def test_a_refused_stop_comes_back_as_an_error(monkeypatch):
    async def lock_line(conn, jid):
        return None

    async def stop(conn, **kw):
        raise ServiceRefusal({"error": "invalid_status", "message": "Card is closed"})
    monkeypatch.setattr(jc_bom_changes, "lock_line_for_card", lock_line)
    monkeypatch.setattr(jcv2, "stop_job_card", stop)
    res = run(amd._apply_amendment(None, _amendment("stop_process")))
    assert res == {"error": "invalid_status", "message": "Card is closed"}


@pytest.mark.parametrize("rt", ["force_unlock", "stop_process"])
def test_a_card_request_must_name_its_card(rt):
    res = run(amd.create_amendment(None, request_type=rt, payload={"reason": "x"},
                                   maker_user_id=1, job_card_id=None))
    assert res["error"] == "invalid_payload"


@pytest.mark.parametrize("rt", ["force_unlock", "stop_process"])
def test_a_second_request_while_the_first_waits_is_refused(rt):
    class _Conn:
        async def fetchval(self, sql, *args):
            s = _norm(sql)
            assert "status IN ('pending_review', 'pending_final')" in s
            assert args == (rt, CARD)
            return 9001

        async def fetchrow(self, *a):
            raise AssertionError("nothing is inserted")
    res = run(amd.create_amendment(_Conn(), request_type=rt, payload={"reason": "x"},
                                   maker_user_id=1, job_card_id=CARD))
    assert res["error"] == "already_requested" and res["request_id"] == 9001


def test_stop_and_unlock_requests_are_checked_by_the_production_head_only():
    for rt in ("force_unlock", "stop_process"):
        assert RA._CHECKER_ROLES_FIRST[rt] == {roles.PRODUCTION_HEAD}
        assert rt in RA._ROLE_ONLY_CHECKS


def test_an_admin_counts_as_a_checker_only_where_admins_count(monkeypatch):
    async def holds(conn, user, *r):
        return False
    monkeypatch.setattr(RA, "holds_role_strictly", holds)
    admin = SimpleNamespace(is_admin=True, role_name="admin")
    assert run(RA._has_role(None, admin, {"production_head"})) is True
    assert run(RA._has_role(None, admin, {"production_head"}, admins_count=False)) is False
    head = SimpleNamespace(is_admin=False, role_name="production_head")
    assert run(RA._has_role(None, head, {"production_head"}, admins_count=False)) is True


def test_a_head_holding_the_role_as_a_second_role_counts(monkeypatch):
    async def holds(conn, user, *r):
        return r == ("production_head",)
    monkeypatch.setattr(RA, "holds_role_strictly", holds)
    user = SimpleNamespace(is_admin=False, role_name="floor_manager")
    assert run(RA._has_role(None, user, {"production_head"}, admins_count=False)) is True


@pytest.mark.parametrize("who", [
    SimpleNamespace(full_name="Floor F", phone=None, is_admin=False),
    SimpleNamespace(full_name="Admin A", phone=None, is_admin=True),
])
def test_only_the_production_head_may_stop_a_card(monkeypatch, who):
    async def not_head(conn, user):
        return False

    async def must_not_run(conn, **kw):
        raise AssertionError("stop must not run")
    monkeypatch.setattr(roles, "is_production_head", not_head)
    monkeypatch.setattr(jcv2, "stop_job_card", must_not_run)
    conn = SimpleNamespace(transaction=lambda: _Ctx(None))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        db_pool=SimpleNamespace(acquire=lambda: _Ctx(conn)))))
    with pytest.raises(HTTPException) as e:
        run(PR.stop_jc_v2(req, CARD, PR.StopJobCardV2Request(reason="x"),
                          SimpleNamespace(add_task=lambda *a, **k: None), user=who))
    assert e.value.status_code == 403
    assert e.value.detail["error"] == "production_head_required"
    assert e.value.detail["request_type"] == "stop_process"


# ── QC verdict ─────────────────────────────────────────────────────────────

def _qc_setup(monkeypatch):
    saved = {}

    async def in_scope(conn, **kw):
        return None

    async def not_locked(conn, jid):
        return None

    async def upsert(conn, **kw):
        saved["qc"] = kw
        return {"saved": True, "result": "pass" if kw["passed"] else "fail"}

    async def remark(conn, **kw):
        saved["remark"] = kw
        return {"row": {"remark_id": 1, **kw}}
    monkeypatch.setattr(PR, "_assert_jc_writable_by_user", in_scope)
    monkeypatch.setattr(jcv2, "assert_not_locked", not_locked)
    monkeypatch.setattr(jcv2, "upsert_qc", upsert)
    monkeypatch.setattr(annex, "add_remark", remark)
    conn = SimpleNamespace(transaction=lambda: _Ctx(None))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        db_pool=SimpleNamespace(acquire=lambda: _Ctx(conn)))))
    user = SimpleNamespace(full_name="QC Q", phone=None, is_admin=False)
    return saved, req, user


def test_a_pass_with_no_findings_is_saved(monkeypatch):
    saved, req, user = _qc_setup(monkeypatch)
    res = run(PR.save_qc_verification_v2(req, CARD, PR.QcVerificationRequest(passed=True), user=user))
    assert saved["qc"]["passed"] is True and saved["qc"]["findings"] is None
    assert saved["qc"]["inspector_user"] == "QC Q"
    assert saved["remark"]["content"] == "[QC verdict: PASS] (no findings recorded)"
    assert saved["remark"]["remark_type"] == "corrective_action"
    assert res["saved"] is True and res["remark"]["remark_id"] == 1


def test_a_fail_is_saved_as_a_deviation(monkeypatch):
    saved, req, user = _qc_setup(monkeypatch)
    run(PR.save_qc_verification_v2(
        req, CARD, PR.QcVerificationRequest(passed=False, findings="  Foreign matter  "), user=user))
    assert saved["qc"]["findings"] == "Foreign matter"
    assert saved["remark"]["remark_type"] == "deviation"
    assert saved["remark"]["content"] == "[QC verdict: FAIL] Foreign matter"


def test_an_empty_qc_save_is_refused(monkeypatch):
    saved, req, user = _qc_setup(monkeypatch)
    with pytest.raises(HTTPException) as e:
        run(PR.save_qc_verification_v2(req, CARD, PR.QcVerificationRequest(findings="  "), user=user))
    assert e.value.status_code == 400 and e.value.detail["error"] == "nothing_to_save"
    assert saved == {}


# ── SFG box status ─────────────────────────────────────────────────────────

def test_received_boxes_are_consumed_when_the_card_finishes():
    conn = _ExecConn()
    run(sfg.consume_received_boxes(conn, CARD))
    sql, args = conn.sql[0]
    assert "SET status = 'CONSUMED'" in sql and "status = 'RECEIVED'" in sql
    assert "received_into_job_card_id = $1" in sql and args == (CARD,)


def test_dispatched_follows_the_batch_both_ways():
    conn = _ExecConn()
    run(sfg.sync_dispatched_boxes(conn, CARD))
    sql, args = conn.sql[0]
    assert "WHEN bt.status = 'closed' THEN 'DISPATCHED' ELSE 'PRINTED'" in sql
    assert "b.status IN ('PRINTED', 'DISPATCHED')" in sql
    assert args == (CARD,)
    assert "DISPATCHED" in sfg._BOX_EDITABLE_STATUSES


# ── new SQL parses ─────────────────────────────────────────────────────────

def test_the_new_sql_parses():
    for sql in (jcv2._REFRESH_PLAN_LINE_SQL, sfg._SYNC_DISPATCHED_SQL):
        pglast.parse_sql(sql)


def test_migration_150_parses_and_has_no_transaction_control():
    path = Path(__file__).resolve().parents[2] / "app" / "db" / "150_job_card_gaps.sql"
    text = path.read_text(encoding="utf-8")
    stmts = pglast.parse_sql(text)
    assert stmts
    kinds = {type(s.stmt).__name__ for s in stmts}
    assert "TransactionStmt" not in kinds    # the runner wraps it in one transaction
