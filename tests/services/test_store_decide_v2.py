"""Stores' decisions and allocation views reach v2 job cards (2026-12-17).

Before: /store/pending-allocations, /store/dashboard and /store/decide read only
store_allocation, which only v1 job cards write, and GET
/job-cards-v2/{id}/allocations looked there by batch number — so for every live
v2 card Stores saw nothing to decide and the card showed no allocations.

Now a v2 card's Stores decision is its floor requisition: raised requisitions
are listed as allocation-like rows (source "floor_requisition"), a decision on
one issues or cancels it through requisition_service (its permission, place and
state rules), and the job card's allocations are its requisitions with the boxes
sent, plus its RM / PM indent lines. v1 store_allocation rows behave as before.

No database: the fake answers each statement by what it reads.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.modules.floor_requisition.services import requisition_service as req_svc
from app.modules.production import router as PR
from app.modules.production.services import store_controller as sc

try:
    import pglast
except ImportError:
    pglast = None

JC, REQ = 40123456, 51234567
RAISED = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)
COLS = [c.strip() for c in req_svc.COLS.split(",")]


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _req(**kw):
    row = {c: None for c in COLS}
    row.update({"requisition_id": REQ, "job_card_id": JC, "warehouse": "A185", "floor": "Production",
                "material_sku_name": "Almond Kernel 25kg", "item_type": "RM",
                "requested_qty": 25, "requested_unit": "kg", "available_qty": 0, "available_unit": "kg",
                "status": "raised", "raised_by": "Floor F", "raised_at": RAISED})
    row.update(kw)
    return row


def _user(**kw):
    u = SimpleNamespace(user_id=7, full_name="Store S", email=None, phone="9", entity="cfpl",
                        role_ids=[3], is_admin=True, allowed_warehouses=[], allowed_floors=[])
    for k, v in kw.items():
        setattr(u, k, v)
    return u


class _Conn:
    def __init__(self, *, tables=("floor_requisition", "floor_requisition_box"), reqs=(),
                 total=None, grants=(), job_card=True, boxes=(), indents=(), dash=None,
                 v1_count=0, v1_rows=()):
        self.tables = set(tables)
        self.reqs = {r["requisition_id"]: dict(r) for r in reqs}
        self.total = len(self.reqs) if total is None else total
        self.grants = list(grants)          # auth_role_permission rows
        self.job_card = job_card
        self.boxes, self.indents = list(boxes), list(indents)
        self.dash = dash
        self.v1_count, self.v1_rows = v1_count, list(v1_rows)
        self.sql: list[str] = []
        self.args: list[tuple] = []
        self.writes: list[str] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    def _log(self, sql, args):
        s = _norm(sql)
        self.sql.append(s)
        self.args.append(args)
        if s.startswith(("UPDATE", "INSERT")):
            self.writes.append(s)
        return s

    async def fetchval(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT to_regclass($1::text)"):
            return args[0] in self.tables
        if "information_schema.columns" in s:
            return False                                   # migration 112 not run
        if s.startswith("SELECT COUNT(*) FROM floor_requisition fr"):
            return self.total
        if s.startswith("SELECT COUNT(*) FROM store_allocation sa"):
            return self.v1_count
        if s.startswith("SELECT COUNT(*) FROM purchase_indent"):
            return 0
        if s.startswith("SELECT COUNT(*) FROM store_allocation"):
            return 1
        if s.startswith("SELECT requested_qty FROM floor_requisition"):
            r = self.reqs.get(args[0])
            return r["requested_qty"] if r else None
        if s.startswith("SELECT status FROM floor_requisition"):
            r = self.reqs.get(args[0])
            return r["status"] if r else None
        if s.startswith("SELECT job_card_id FROM store_allocation"):
            return 900
        raise AssertionError(f"unexpected fetchval: {s[:120]}")

    async def fetchrow(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT job_card_id, job_card_number FROM job_card_v2"):
            return {"job_card_id": JC, "job_card_number": "PLAN-9-L1-S1"} if self.job_card else None
        if s.startswith("SELECT requisition_id, job_card_id") and "FROM floor_requisition WHERE requisition_id" in s:
            return self.reqs.get(args[0])
        if s.startswith("UPDATE floor_requisition SET"):
            r = self.reqs.get(args[0])
            if not r or r["status"] != args[1]:
                return None
            if "status = 'issued'" in s:
                r.update(status="issued", issued_qty=args[2], issued_unit=r["requested_unit"],
                         issue_note=args[3], issued_by=args[4], issued_at=RAISED)
            else:
                r.update(status="cancelled", cancel_reason=args[2], cancelled_by=args[3],
                         cancelled_at=RAISED)
            return dict(r)
        if "FROM floor_requisition fr JOIN job_card_v2 jc" in s and "FILTER" in s:
            return self.dash
        if s.startswith("SELECT * FROM store_allocation WHERE allocation_id"):
            return {"allocation_id": args[0], "reqd_qty": 10, "indent_type": "rm", "indent_id": 3,
                    "material_sku_name": "Sugar", "job_card_id": 900, "entity": "cfpl"}
        if "FROM inventory_batch" in s:
            return {"on_hand": 0, "floor_qty": 0}
        raise AssertionError(f"unexpected fetchrow: {s[:120]}")

    async def fetch(self, sql, *args):
        s = self._log(sql, args)
        if "FROM auth_role_permission" in s:
            return self.grants
        if "FROM floor_requisition fr JOIN job_card_v2 jc" in s:
            rows = [{**r, "job_card_number": "PLAN-9-L1-S1", "fg_sku_name": "Roasted Almonds",
                     "customer_name": "Acme", "batch_number": "P9-L1-S1", "process_name": "Roasting",
                     "factory": "A-185", "entity": "cfpl", "job_card_status": "unlocked"}
                    for r in self.reqs.values() if r["status"] == "raised"]
            return rows[args[-1]:args[-1] + args[-2]]
        if s.startswith("SELECT fr.requisition_id") and "WHERE fr.job_card_id = $1" in s:
            return list(self.reqs.values())
        if "FROM floor_requisition_box" in s:
            return self.boxes
        if "FROM job_card_rm_indent_v2" in s:
            return self.indents
        if "FROM store_allocation sa JOIN job_card jc" in s:
            return self.v1_rows
        if s.startswith("SELECT decision FROM store_allocation"):
            return [{"decision": "approved"}]
        if "FROM inventory_batch" in s or "FROM offgrade_inventory" in s:
            return []
        raise AssertionError(f"unexpected fetch: {s[:120]}")

    async def execute(self, sql, *args):
        self._log(sql, args)
        return "UPDATE 1"


def _assert_sql_parses(conn):
    if pglast is None:
        return
    for s in conn.sql:
        pglast.parse_sql(s)


def run(coro):
    return asyncio.run(coro)


# ── pending list ───────────────────────────────────────────────────────────

def test_raised_requisitions_are_listed_as_allocation_rows():
    conn = _Conn(reqs=[_req()])
    out = run(sc.get_pending_allocations(conn, entity="CFPL", page=1, page_size=50, user=_user()))
    assert out["pagination"]["total"] == 1
    row = out["results"][0]
    assert row["source"] == "floor_requisition" and row["requisition_id"] == REQ
    assert row["allocation_id"] is None and row["decision"] == "pending"
    assert row["job_card_id"] == JC and row["job_card_number"] == "PLAN-9-L1-S1"
    assert row["material_sku_name"] == "Almond Kernel 25kg"
    assert row["reqd_qty"] == 25.0 and row["unit"] == "kg" and row["indent_type"] == "rm"
    assert row["raised_at"] == RAISED.isoformat()
    # v1 tables absent here: never read.
    assert not any("store_allocation" in s for s in conn.sql if not s.startswith("SELECT to_regclass"))
    count = next(s for s in conn.sql if s.startswith("SELECT COUNT(*) FROM floor_requisition fr"))
    assert "fr.status = $1" in count and "LOWER(jc.entity) = LOWER($2)" in count
    _assert_sql_parses(conn)


def test_the_list_keeps_to_the_callers_granted_places():
    conn = _Conn(reqs=[_req()])
    run(sc.get_pending_allocations(conn, user=_user(allowed_warehouses=["A-185"],
                                                     allowed_floors=["Production"])))
    i = next(i for i, s in enumerate(conn.sql) if s.startswith("SELECT COUNT(*) FROM floor_requisition fr"))
    assert "fr.warehouse = ANY($2)" in conn.sql[i] and "UPPER(fr.floor) = ANY($3)" in conn.sql[i]
    assert conn.args[i][1:] == (["A185"], ["PRODUCTION"])


def test_one_page_runs_across_v1_rows_then_requisitions():
    v1 = {"allocation_id": 11, "entity": "cfpl", "material_sku_name": "Sugar", "job_card_id": 900}
    conn = _Conn(tables=("store_allocation", "job_card", "floor_requisition"),
                 reqs=[_req(), _req(requisition_id=REQ + 1, material_sku_name="Salt")],
                 v1_count=1, v1_rows=[v1])
    p1 = run(sc.get_pending_allocations(conn, page=1, page_size=2, user=_user()))
    assert [r["source"] for r in p1["results"]] == ["store_allocation", "floor_requisition"]
    assert p1["pagination"]["total"] == 3 and p1["pagination"]["total_pages"] == 2
    p2 = run(sc.get_pending_allocations(conn, page=2, page_size=2, user=_user()))
    assert [r.get("requisition_id") for r in p2["results"]] == [REQ + 1]


def test_the_dashboard_counts_requisitions():
    conn = _Conn(dash={"pending": 4, "issued_today": 2, "cancelled_today": 1})
    out = run(sc.get_store_dashboard(conn, "cfpl", user=_user()))
    assert out["pending"] == 4 and out["approved_today"] == 2 and out["rejected_today"] == 1
    assert out["floor_requisitions"] == {"pending": 4, "issued_today": 2, "cancelled_today": 1}
    q = next(s for s in conn.sql if "FILTER" in s)
    assert "AT TIME ZONE 'Asia/Kolkata'" in q and "LOWER(jc.entity) = LOWER($1)" in q
    _assert_sql_parses(conn)


# ── decide ─────────────────────────────────────────────────────────────────

def test_approving_a_requisition_issues_the_qty_asked_for():
    conn = _Conn(reqs=[_req()])
    out = run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "approved",
                                           "allocation_id": None}], "body name", "cfpl", user=_user()))
    assert out["processed"] == 1
    got = out["requisitions"][0]
    assert got["source"] == "floor_requisition" and got["requisition"]["status"] == "issued"
    assert got["requisition"]["issued_qty"] == 25.0
    assert got["requisition"]["issued_by"] == "Store S"      # the token's user, not decided_by
    assert not any("store_allocation" in s or "store_alert" in s for s in conn.writes)
    _assert_sql_parses(conn)


def test_partial_issues_the_given_qty_and_needs_one():
    conn = _Conn(reqs=[_req()])
    out = run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "partial",
                                           "approved_qty": 10.5, "note": "rest Monday"}],
                                   "x", "cfpl", user=_user()))
    req = out["requisitions"][0]["requisition"]
    assert req["issued_qty"] == 10.5 and req["issue_note"] == "rest Monday"
    with pytest.raises(req_svc.RequisitionError) as e:
        run(sc.decide_allocation(_Conn(reqs=[_req()]), [{"requisition_id": REQ, "decision": "partial"}],
                                 "x", "cfpl", user=_user()))
    assert e.value.error == "qty_required"


def test_rejecting_cancels_with_the_reason_and_needs_one():
    conn = _Conn(reqs=[_req()])
    out = run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "rejected",
                                           "rejection_reason": "Out of stock",
                                           "rejection_detail": "next lot Friday"}],
                                   "x", "cfpl", user=_user()))
    req = out["requisitions"][0]["requisition"]
    assert req["status"] == "cancelled" and req["cancel_reason"] == "Out of stock - next lot Friday"
    with pytest.raises(req_svc.RequisitionError) as e:
        run(sc.decide_allocation(_Conn(reqs=[_req()]), [{"requisition_id": REQ, "decision": "rejected"}],
                                 "x", "cfpl", user=_user()))
    assert e.value.error == "reason_required"


def test_a_requisition_already_decided_is_refused():
    conn = _Conn(reqs=[_req(status="issued")])
    with pytest.raises(req_svc.RequisitionError) as e:
        run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "approved"}],
                                 "x", "cfpl", user=_user()))
    assert e.value.status == 409 and e.value.error == "status_changed"


def test_the_floor_requisition_permission_is_still_needed():
    # store.edit got the caller here; without floor_requisitions.issue it stops.
    conn = _Conn(reqs=[_req()], grants=[])
    with pytest.raises(req_svc.RequisitionError) as e:
        run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "approved"}],
                                 "x", "cfpl", user=_user(is_admin=False)))
    assert e.value.status == 403 and "floor_requisitions/issue" in e.value.message
    assert conn.writes == []
    i = next(i for i, s in enumerate(conn.sql) if "FROM auth_role_permission" in s)
    assert conn.args[i][1:] == ("production", "floor_requisitions", None, "issue")

    allowed = _Conn(reqs=[_req()], grants=[{"allowed_entities": None, "allowed_warehouses": None,
                                           "allowed_floors": None}])
    out = run(sc.decide_allocation(allowed, [{"requisition_id": REQ, "decision": "rejected",
                                              "rejection_reason": "No stock"}],
                                   "x", "cfpl", user=_user(is_admin=False)))
    assert out["requisitions"][0]["requisition"]["status"] == "cancelled"


def test_a_requisition_outside_the_callers_places_is_refused():
    # Store (who may issue) is limited by warehouse only, every floor of it (22 Dec 2026),
    # so "outside" is another warehouse.
    conn = _Conn(reqs=[_req()])
    with pytest.raises(HTTPException) as e:
        run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "approved"}],
                                 "x", "cfpl", user=_user(allowed_warehouses=["W202"], allowed_floors=["Store"])))
    assert e.value.status_code == 403 and e.value.detail["error"] == "warehouse_not_allowed"
    assert conn.writes == []


def test_store_approves_a_requisition_from_another_floor_of_its_warehouse(monkeypatch):
    async def _no_event(*a, **k):
        return None
    monkeypatch.setattr(sc.events, "store_alert_created", _no_event)
    conn = _Conn(reqs=[_req()])        # A185 · Production
    out = run(sc.decide_allocation(conn, [{"requisition_id": REQ, "decision": "rejected",
                                           "rejection_reason": "No stock"}],
                                   "x", "cfpl", user=_user(allowed_warehouses=["A185"], allowed_floors=["A185 Stores"])))
    assert out["requisitions"][0]["requisition"]["status"] == "cancelled"


def test_v1_and_v2_decisions_in_one_request(monkeypatch):
    async def _no_event(*a, **k):
        return None
    monkeypatch.setattr(sc.events, "store_alert_created", _no_event)
    conn = _Conn(reqs=[_req()])
    out = run(sc.decide_allocation(conn, [
        {"allocation_id": 11, "decision": "approved", "requisition_id": None},
        {"requisition_id": REQ, "decision": "approved"}], "Store S", "cfpl", user=_user()))
    assert out["processed"] == 2 and len(out["requisitions"]) == 1
    # The v1 row went the v1 way, and only it fed the v1 job card roll-up.
    assert any(s.startswith("UPDATE store_allocation SET") for s in conn.writes)
    assert any(s.startswith("UPDATE job_card_rm_indent SET") for s in conn.writes)
    lookups = [a for s, a in zip(conn.sql, conn.args)
               if s.startswith("SELECT job_card_id FROM store_allocation")]
    assert lookups == [(11,)]


def test_the_decide_body_takes_one_row_kind():
    assert PR.AllocationDecision(requisition_id=REQ, decision="approved").allocation_id is None
    assert PR.AllocationDecision(allocation_id=1, decision="approved").requisition_id is None
    with pytest.raises(ValidationError):
        PR.AllocationDecision(decision="approved")
    with pytest.raises(ValidationError):
        PR.AllocationDecision(allocation_id=1, requisition_id=REQ, decision="approved")


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


def test_the_decide_route_answers_a_refusal_as_its_http_status():
    conn = _Conn(reqs=[_req(status="cancelled")])
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool(conn))))
    body = PR.AllocationRequest(decided_by="x", decisions=[
        PR.AllocationDecision(requisition_id=REQ, decision="approved")])
    with pytest.raises(HTTPException) as e:
        run(PR.store_decide(req, body, entity="cfpl", user=_user()))
    assert e.value.status_code == 409
    assert e.value.detail["error"] == "status_changed"


# ── a v2 card's allocations ────────────────────────────────────────────────

def test_a_v2_cards_allocations_are_its_requisitions_boxes_and_indents():
    box = {"requisition_id": REQ, "box_code": "B-1", "source": "scanned", "box_table": "po_box",
           "box_number": None, "transaction_no": "TX1", "article": "Almond Kernel 25kg",
           "stock_type": None, "lot_number": "L1", "net_weight": 25, "gross_weight": 25.4,
           "count": None, "recorded_by": "Store S", "recorded_at": RAISED}
    indent = {"indent_type": "rm", "indent_id": 3, "material_sku_name": "Almond Kernel 25kg",
              "uom": "KGS", "reqd_qty": 24, "gross_qty": 25, "issued_qty": 25, "status": "fulfilled"}
    conn = _Conn(reqs=[_req(status="issued", issued_qty=25, issued_unit="kg", issued_by="Store S",
                            issued_at=RAISED)], boxes=[box], indents=[indent])
    out = run(sc.get_job_card_v2_allocations(conn, JC))

    assert out["job_card_id"] == JC and out["job_card_number"] == "PLAN-9-L1-S1"
    a = out["allocations"][0]
    assert a["requisition_id"] == REQ and a["status"] == "issued" and a["source"] == "floor_requisition"
    assert a["requested_qty"] == 25.0 and a["issued_qty"] == 25.0 and a["issued_unit"] == "kg"
    assert a["issued_by"] == "Store S" and a["issued_at"] == RAISED.isoformat()
    assert [b["box_code"] for b in a["boxes"]] == ["B-1"]
    assert a["boxes"][0]["article_mismatch"] is False
    assert a["box_totals"] == {"boxes": 1, "net_weight": 25.0, "gross_weight": 25.4}
    assert out["indents"] == [{"indent_type": "rm", "indent_id": 3,
                               "material_sku_name": "Almond Kernel 25kg", "uom": "KGS",
                               "reqd_qty": 24.0, "gross_qty": 25.0, "issued_qty": 25.0,
                               "status": "fulfilled"}]
    # store_allocation is not read any more.
    assert not any("store_allocation" in s for s in conn.sql)
    _assert_sql_parses(conn)


def test_a_missing_card_has_no_allocations():
    assert run(sc.get_job_card_v2_allocations(_Conn(job_card=False), JC)) is None


def test_the_allocations_route_404s_a_missing_card():
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool(_Conn(job_card=False)))))
    with pytest.raises(HTTPException) as e:
        run(PR.get_allocations_v2(req, JC, user=_user()))
    assert e.value.status_code == 404
