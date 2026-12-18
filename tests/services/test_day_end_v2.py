"""Day-end summary and dispatch read v2 job cards (2026-12-17).

Before: GET /day-end/summary and PUT /day-end/dispatch read only the v1 tables
(job_card, production_order, job_card_output, job_card_byproduct), so every live
v2 packaging card was missing from the summary and a dispatch of one was refused
as job_card_not_found.

Now the summary lists the day's completed FG-stage v2 cards (IST day, by
end_time) with output summed over batches, off-grade from
job_card_byproducts_v2 and what the FG dispatch log already holds. A dispatch of
a v2 card goes through fg_dispatch_service.dispatch_fg — the Plan List's
Dispatch — one whole batch at a time, never more than the card made and never
the same batch twice. v1 is read only where its tables still exist.

No database: the fake answers each statement by what it reads.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.modules.production import router as PR
from app.modules.production.services import day_end
from app.modules.production.services import fg_dispatch_service as fgd

try:
    import pglast
except ImportError:          # optional, as in test_ledger_leaves.py
    pglast = None

CARD, LINE = 40123456, 7001
DAY = date(2026, 12, 17)


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _summary_row(**kw):
    row = {"job_card_id": CARD, "job_card_number": "PLAN-9-L1-S3", "fg_sku_name": "Roasted Almonds 200g",
           "customer_name": "Acme", "batch_number": "P9-L1-S3", "planned_qty_kg": 100,
           "planned_qty_units": 500, "uom": "PCS", "step_number": 3, "status": "completed",
           "plan_id": 9, "plan_line_id": LINE, "factory": "A-185", "floor": "FG store",
           "dispatched_to_next_kg": 0,
           "completed_at": datetime(2026, 12, 17, 6, 30, tzinfo=timezone.utc),
           "out_kg": 90, "out_units": 450, "loss_kg": 2, "rm_kg": 100,
           "offgrade_kg": 5, "wastage_kg": 1}
    row.update(kw)
    return row


def _batch(bid, number, kg, units=0):
    return {"batch_id": bid, "batch_number": number, "batch_date": None, "status": "closed",
            "produced_qty_kg": kg, "fg_actual_kg": kg, "fg_actual_units": units,
            "out_kg": kg, "out_units": units}


class _Conn:
    """v2 job card, its batches and dispatch log; v1 tables absent unless told."""

    def __init__(self, *, card=None, batches=(), sent=(), summary=(), v1_tables=False,
                 emails=("billing@x.in",)):
        self.card = card
        self.batches = list(batches)
        self.sent = list(sent)              # (job_card_id, batch_id, qty_kg)
        self.summary = list(summary)
        self.v1_tables = v1_tables
        self.emails = list(emails)
        self.sql: list[str] = []
        self.args: list[tuple] = []
        self.logged: list[tuple] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    def _log(self, sql, args):
        s = _norm(sql)
        self.sql.append(s)
        self.args.append(args)
        return s

    async def fetch(self, sql, *args):
        s = self._log(sql, args)
        if "FROM job_card_v2 jc LEFT JOIN LATERAL" in s:
            return self.summary
        if "FROM fg_dispatch_log_v2" in s:
            ids = set(args[0])
            return [{"job_card_id": j, "batch_id": b, "qty_kg": q} for j, b, q in self.sent if j in ids]
        if "FROM job_card_batch_v2 b" in s:
            return self.batches
        if "output_kind = 'FG'" in s and "FROM job_card_v2 j" in s:     # dispatch_fg's cards
            return [{"job_card_id": CARD, "job_card_number": "PLAN-9-L1-S3", "plan_id": 9,
                     "fg_sku_name": "Roasted Almonds 200g", "customer_name": "Acme",
                     "factory": "A-185", "floor": "FG store", "entity": "cfpl",
                     "status": "completed", "uom": "PCS"}]
        if "auth_user" in s:
            return [{"email": e} for e in self.emails]
        raise AssertionError(f"unexpected fetch: {s[:120]}")

    async def fetchrow(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT job_card_id, job_card_number, plan_line_id, output_kind"):
            return self.card if self.card and args[0] == self.card["job_card_id"] else None
        if s.startswith("SELECT jc.job_card_number, o.fg_actual_kg FROM job_card jc"):
            return {"job_card_number": "JC-1", "fg_actual_kg": 80.0} if args[0] == 1 else None
        raise AssertionError(f"unexpected fetchrow: {s[:120]}")

    async def fetchval(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT to_regclass"):
            return self.v1_tables
        if s.startswith("INSERT INTO fg_dispatch_log_v2"):
            self.logged.append(args)
            return args[0]
        raise AssertionError(f"unexpected fetchval: {s[:120]}")

    async def execute(self, sql, *args):
        self._log(sql, args)
        return "UPDATE 1"


def _v2_card(**kw):
    card = {"job_card_id": CARD, "job_card_number": "PLAN-9-L1-S3", "plan_line_id": LINE,
            "output_kind": "FG", "entity": "cfpl", "status": "completed"}
    card.update(kw)
    return card


@pytest.fixture(autouse=True)
def _mail_off(monkeypatch):
    monkeypatch.setattr(fgd.mail_service, "_send", lambda *a, **k: True)


def _assert_sql_parses(conn):
    if pglast is None:
        return
    for s in conn.sql:
        pglast.parse_sql(s)


# ── summary ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_summary_lists_the_days_completed_v2_packaging_cards():
    conn = _Conn(summary=[_summary_row()],
                 batches=[_batch(501, 1, 40.0, 200), _batch(502, 2, 50.0, 250)],
                 sent=[(CARD, 501, 40.0)])
    out = await day_end.get_day_end_summary(conn, "CFPL", DAY)

    assert out["date"] == "2026-12-17" and out["completed_orders"] == 1
    item = out["items"][0]
    assert item["source"] == "v2" and item["job_card_id"] == CARD
    assert item["fg_actual_kg"] == 90.0 and item["fg_actual_units"] == 450.0
    assert item["fg_expected_kg"] == 100.0 and item["batch_size_kg"] == 100.0
    assert item["offgrade_kg"] == 5.0 and item["process_loss_kg"] == 2.0
    assert item["net_output_kg"] == 95.0 and item["yield_pct"] == 90.0
    assert item["dispatch_qty"] == 40.0 and item["undispatched_kg"] == 50.0
    assert item["dispatched_to_next_kg"] == 0.0
    assert [(b["batch_id"], b["dispatched"]) for b in item["batches"]] == [(501, True), (502, False)]
    assert out["total_fg_output_kg"] == 90.0 and out["total_dispatch_kg"] == 40.0
    assert out["total_offgrade_kg"] == 5.0 and out["total_process_loss_kg"] == 2.0

    q = next(s for s in conn.sql if "FROM job_card_v2 jc LEFT JOIN LATERAL" in s)
    for part in ("jc.output_kind = 'FG'", "jc.deleted_at IS NULL",
                 "jc.status IN ('completed', 'closed')", "LOWER(jc.entity) = LOWER($1)",
                 "COALESCE(jc.end_time, jc.updated_at) AT TIME ZONE 'Asia/Kolkata'",
                 "x.deleted_at IS NULL", "y.deleted_at IS NULL", "LEFT(y.category, 3) <> 'pm_'"):
        assert part in q
    assert conn.args[conn.sql.index(q)] == ("CFPL", DAY)
    # v1 tables absent: no v1 statement ran.
    assert not any("FROM job_card jc" in s for s in conn.sql)
    _assert_sql_parses(conn)


@pytest.mark.asyncio
async def test_summary_defaults_to_today_in_ist(monkeypatch):
    monkeypatch.setattr(day_end, "ist_today", lambda: DAY)
    conn = _Conn()
    out = await day_end.get_day_end_summary(conn, "cfpl")
    assert out["date"] == "2026-12-17" and out["items"] == []


def test_ist_today_is_the_indian_calendar_day():
    # 20:00 UTC on the 16th is already the 17th in India.
    late = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    assert late.astimezone(day_end.IST).date() == DAY


# ── dispatch ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_v2_card_is_dispatched_through_the_plan_list_dispatch():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0, 200), _batch(502, 2, 50.0, 250)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 90.0}],
                                      "cfpl", dispatched_by="Ravi K")
    assert out["updated"] == 1
    assert [(d["batch_id"], d["qty_kg"]) for d in out["dispatches"]] == [(501, 40.0), (502, 50.0)]
    # One fg_dispatch_log_v2 row per batch, by the caller, against the line's packaging card.
    assert [(a[2], a[3], a[5], a[8], a[23]) for a in conn.logged] == [
        (LINE, CARD, 501, 40.0, "Ravi K"), (LINE, CARD, 502, 50.0, "Ravi K")]
    # Nothing v1 was written.
    assert not any(s.startswith(("UPDATE job_card ", "INSERT INTO floor_movement")) for s in conn.sql)
    _assert_sql_parses(conn)


@pytest.mark.asyncio
async def test_a_qty_is_filled_by_whole_batches_oldest_first():
    conn = _Conn(card=_v2_card(), batches=[_batch(502, 2, 50.0), _batch(501, 1, 40.0)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 40.0}], "cfpl")
    assert [d["batch_id"] for d in out["dispatches"]] == [501]


@pytest.mark.asyncio
async def test_a_qty_that_is_not_whole_batches_is_refused_and_nothing_is_written():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0), _batch(502, 2, 50.0)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 60.0}], "cfpl")
    assert out["error"] == "not_whole_batches"
    assert "batch 1 = 40.000 kg" in out["message"] and "batch 2 = 50.000 kg" in out["message"]
    assert conn.logged == []


@pytest.mark.asyncio
async def test_never_more_than_the_card_made_less_what_went_already():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0), _batch(502, 2, 50.0)],
                 sent=[(CARD, 501, 40.0)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 90.0}], "cfpl")
    assert out["error"] == "over_dispatch"
    assert "made 90.000 kg and 50.000 kg of it is not dispatched yet" in out["message"]
    assert conn.logged == []


@pytest.mark.asyncio
async def test_a_named_batch_goes_out_whole_and_only_once():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0), _batch(502, 2, 50.0)],
                 sent=[(CARD, 501, 40.0)])
    ok = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 50.0,
                                             "batch_id": 502, "num_boxes": 10}], "cfpl")
    assert [d["batch_id"] for d in ok["dispatches"]] == [502]
    assert conn.logged[0][10] == 10                          # num_boxes passed through

    again = await day_end.bulk_dispatch(_Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0)],
                                              sent=[(CARD, 501, 40.0)]),
                                        [{"job_card_id": CARD, "dispatch_qty": 40.0, "batch_id": 501}],
                                        "cfpl")
    assert again["error"] == "batch_already_dispatched"


@pytest.mark.asyncio
async def test_a_named_batch_is_not_split():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0)])
    part = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 30.0,
                                               "batch_id": 501}], "cfpl")
    assert part["error"] == "not_whole_batches" and "dispatch 40.000 kg" in part["message"]
    over = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 41.0,
                                               "batch_id": 501}], "cfpl")
    assert over["error"] == "over_dispatch"
    missing = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 40.0,
                                                  "batch_id": 999}], "cfpl")
    assert missing["error"] == "batch_not_found"
    assert conn.logged == []


@pytest.mark.asyncio
async def test_the_same_batch_twice_in_one_request_is_refused():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0)])
    out = await day_end.bulk_dispatch(conn, [
        {"job_card_id": CARD, "dispatch_qty": 40.0, "batch_id": 501},
        {"job_card_id": CARD, "dispatch_qty": 40.0, "batch_id": 501}], "cfpl")
    assert out["error"] == "batch_already_dispatched"
    assert conn.logged == []                                 # checked before any write


@pytest.mark.asyncio
async def test_a_card_with_no_output_is_refused():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 0.0)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 5.0}], "cfpl")
    assert out["error"] == "no_output"


@pytest.mark.asyncio
async def test_only_packaging_cards_of_the_entity_are_dispatched():
    wip = await day_end.bulk_dispatch(_Conn(card=_v2_card(output_kind="WIP")),
                                      [{"job_card_id": CARD, "dispatch_qty": 5.0}], "cfpl")
    assert wip["error"] == "not_final_stage"
    other = await day_end.bulk_dispatch(_Conn(card=_v2_card(entity="cdpl")),
                                        [{"job_card_id": CARD, "dispatch_qty": 5.0}], "cfpl")
    assert other["error"] == "wrong_entity"


@pytest.mark.asyncio
async def test_a_card_with_nothing_entered_is_skipped():
    conn = _Conn(card=_v2_card(), batches=[_batch(501, 1, 40.0)])
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": CARD, "dispatch_qty": 0}], "cfpl")
    assert out == {"updated": 0, "dispatches": []}


@pytest.mark.asyncio
async def test_an_unknown_card_with_v1_tables_dropped_is_not_found():
    out = await day_end.bulk_dispatch(_Conn(), [{"job_card_id": 1, "dispatch_qty": 5.0}], "cfpl")
    assert out["error"] == "job_card_not_found"


@pytest.mark.asyncio
async def test_source_v1_skips_the_v2_lookup():
    conn = _Conn(card=_v2_card(job_card_id=1), v1_tables=True)
    out = await day_end.bulk_dispatch(conn, [{"job_card_id": 1, "dispatch_qty": 90.0,
                                              "source": "v1"}], "cfpl")
    assert out["error"] == "over_dispatch" and "made 80.000 kg" in out["message"]   # the v1 card
    assert not any(s.startswith("SELECT job_card_id, job_card_number, plan_line_id") for s in conn.sql)


def test_the_route_body_takes_batch_and_transport_fields():
    item = PR.DispatchItem(job_card_id=CARD, dispatch_qty=40, batch_id=501, source="v2",
                           num_boxes=3, vehicle_number="MH01AB1234")
    d = item.model_dump()
    assert d["batch_id"] == 501 and d["source"] == "v2" and d["vehicle_number"] == "MH01AB1234"
    assert PR.DispatchItem(job_card_id=1, dispatch_qty=1).model_dump()["batch_id"] is None
