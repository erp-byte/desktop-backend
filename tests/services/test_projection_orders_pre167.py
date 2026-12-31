"""Before migration 167 is applied (its ALTER can miss its lock at a restart, or
the runner stops at an earlier failure) the server still starts. Then only the
projection screens may be off: the shared production paths — plan create, job
card pages, qty edits, reservations, gates, projection edits — must not read
plan_line_so_link or production_plan_line_v2.projection_id, which don't exist.

A failed read can't be caught mid-request (Postgres aborts the transaction), so
the server checks the schema once at startup (projection_orders.probe_schema)
and the shared paths use the pre-167 SQL when it isn't there."""
from __future__ import annotations

import re

import pytest

from app.modules.production.services import job_card_v2
from app.modules.production.services import plan_v2
from app.modules.production.services import projection_orders as P
from app.modules.production.services import refusals
from app.modules.production.services import so_reservation as R

# SQL that only works once 167 is applied. "NULL::bigint AS projection_id" is
# the pre-167 stand-in and is allowed.
NEEDS_167 = re.compile(r"plan_line_so_link|(?<!AS )\bprojection_id\b")


@pytest.fixture
def pre167(monkeypatch):
    monkeypatch.setattr(P, "_schema_ready", False)


class Strict:
    """Answers by marker like the other fakes; any SQL that needs 167 fails as
    Postgres would (UndefinedColumn / UndefinedTable)."""

    def __init__(self, answers=(), needs=NEEDS_167):
        self.answers = list(answers)
        self.needs = needs
        self.sql: list[str] = []

    async def _q(self, kind, sql, args):
        s = " ".join(sql.split())
        self.sql.append(s)
        assert not self.needs.search(s), f"needs migration 167: {s[:160]}"
        for k, marker, val in self.answers:
            if k == kind and marker in s:
                return val
        raise AssertionError(f"unexpected {kind}: {s[:160]}")

    async def fetchrow(self, sql, *a):
        return await self._q("fetchrow", sql, a)

    async def fetch(self, sql, *a):
        return await self._q("fetch", sql, a)

    async def fetchval(self, sql, *a):
        return await self._q("fetchval", sql, a)

    async def execute(self, sql, *a):
        s = " ".join(sql.split())
        self.sql.append(s)
        assert not self.needs.search(s), f"needs migration 167: {s[:160]}"
        return "UPDATE 1"


# ── the startup check ─────────────────────────────────────────────────────

class _Probe:
    def __init__(self, answer):
        self.answer = answer
        self.sql = None

    async def fetchval(self, sql, *a):
        self.sql = sql
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.asyncio
async def test_the_startup_check_reads_the_catalog_and_sets_the_flag(monkeypatch):
    monkeypatch.setattr(P, "_schema_ready", True)
    probe = _Probe(False)
    assert await P.probe_schema(probe) is False
    assert P.schema_ready() is False
    assert "plan_line_so_link" in probe.sql and "projection_id" in probe.sql
    assert await P.probe_schema(_Probe(True)) is True
    assert P.schema_ready() is True


@pytest.mark.asyncio
async def test_a_failed_startup_check_keeps_the_flag(monkeypatch):
    monkeypatch.setattr(P, "_schema_ready", True)
    assert await P.probe_schema(_Probe(RuntimeError("db down"))) is True
    assert P.schema_ready() is True


def test_the_flag_defaults_to_ready():
    # Code that never starts the app (scripts, tests) behaves as with 167.
    import inspect
    assert re.search(r"^_schema_ready = True$", inspect.getsource(P), re.M)


# ── the shared paths before 167 ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_no_line_is_a_projection_line_before_167(pre167):
    conn = Strict()
    assert await P.projection_of_line(conn, 5) is None
    assert await P.waiting_for_line(conn, 5) is None
    assert await P.waiting_refusal_for_card(conn, 5001) is None
    assert await P.waiting_refusal_for_card(conn, 5001, packing_only=True) is None
    assert conn.sql == []


@pytest.mark.asyncio
async def test_new_lines_before_167(pre167):
    conn = Strict()
    # An SO line is untouched.
    assert await P.check_new_line(conn, {"fg_sku_name": "X", "planned_qty_kg": 10,
                                         "linked_so_fulfillment_ids": [11]}) is None
    # A projection line is refused with a plain reason, not a 500.
    err = await P.check_new_line(conn, {"fg_sku_name": "X", "planned_qty_kg": 10,
                                        "projection_id": 41000001})
    assert err["error"] == "projection_line" and "167" in err["message"]
    assert conn.sql == []


def test_plan_create_before_167_names_no_projection_column(pre167):
    from tests.services.test_plan_create_rollback import FakeConn, _body, _post

    class Recording(FakeConn):
        line_sql: list[str] = []

        async def fetchval(self, sql, *args):
            if "INSERT INTO production_plan_line_v2" in sql:
                self.line_sql.append(sql)
                assert len(args) == 12, args
            return await super().fetchval(sql, *args)

    conn = Recording(boms={"Almond Classic 500g": 77})
    line = {"fg_sku_name": "Almond Classic 500g", "customer_name": "HW Wellness",
            "planned_qty_kg": 100.0, "planned_qty_units": 200, "linked_so_fulfillment_ids": []}
    out = _post(conn, _body(line))
    assert out["plan_id"] and len(out["plan_line_ids"]) == 1
    assert conn.line_sql and not NEEDS_167.search(conn.line_sql[0])


@pytest.mark.asyncio
async def test_reservation_rows_before_167(pre167):
    row = {"planned_qty_kg": 0, "planned_qty_units": 0, "pending_qty_kg": 100,
           "pending_qty_units": 200, "others_kg": 0, "others_units": 0}
    conn = Strict([("fetch", "FROM so_fulfillment_v2 sf",
                    [{"fid": 11, **row}, {"fid": 12, **row}])])
    parts = await R.reserve(conn, [11, 12], kg=150, units=300)
    assert parts == {11: (100.0, 200.0), 12: (50.0, 100.0)}


@pytest.mark.asyncio
async def test_qty_sync_reads_no_projection_column_before_167(pre167):
    conn = Strict([("fetchrow", "FROM production_plan_line_v2",
                    {"linked_so_fulfillment_ids": [], "projection_id": None,
                     "planned_qty_kg": 100, "planned_qty_units": 200})])
    out = await job_card_v2.sync_so_from_qty_delta(conn, 7, delta_kg=-5, delta_units=-10)
    assert out == {"synced": False, "reason": "no_linked_fulfillments"}


@pytest.mark.asyncio
async def test_projection_edit_finds_no_orders_before_167(pre167):
    from app.modules.projections.services import projection_service as S
    # The projection table's own projection_id is migration 166's; only plan
    # lines' is 167's.
    conn = Strict([("fetchrow", "FROM projection WHERE projection_id",
                    {"sku_id": 9, "quantity_kg": 440})],
                  needs=re.compile(r"plan_line_so_link|production_plan_line_v2"))
    current, plan_ids, ordered = await S._locked_with_orders(conn, 41000001)
    assert current["sku_id"] == 9 and plan_ids == [] and ordered == 0
    assert not any("production_plan_line_v2" in s for s in conn.sql)


def test_line_wait_columns_before_and_after_167(monkeypatch):
    monkeypatch.setattr(P, "_schema_ready", False)
    assert not NEEDS_167.search(P.line_wait_sql("l"))
    assert not NEEDS_167.search(P.projection_id_sql())
    monkeypatch.setattr(P, "_schema_ready", True)
    assert "plan_line_so_link" in P.line_wait_sql("l") and "AS waiting_for_so" in P.line_wait_sql("l")
    assert P.projection_id_sql("l") == "l.projection_id"
    assert P.projection_id_sql() == "projection_id"


def test_merges_and_consolidate_use_the_wait_columns():
    import inspect
    for fn in (job_card_v2.create_merged_process_run, job_card_v2.consolidate_plan_lines_for_merge,
               plan_v2.validate_process_merge):
        src = inspect.getsource(fn)
        assert "line_wait_sql" in src or "projection_id_sql" in src, fn.__name__
        assert "plan_line_so_link" not in src, fn.__name__


# ── merged runs: 409, and the merge check doesn't offer a waiting line ────

def test_a_waiting_line_refused_from_a_merged_run_is_a_409():
    exc = refusals.to_http(refusals.ServiceRefusal({"error": "projection_not_linked", "message": "x"}))
    assert exc.status_code == 409


class _MergeConn:
    def __init__(self, rows):
        self.rows = rows
        self.sql: list[str] = []

    async def fetch(self, sql, *a):
        s = " ".join(sql.split())
        self.sql.append(s)
        if "FROM production_plan_line_v2 l" in s:
            return self.rows
        if "FROM production_plan_step_v2" in s or "FROM bom_process_route" in s:
            return []
        raise AssertionError(f"unexpected fetch: {s[:120]}")


def _merge_row(line_id, waiting):
    return {"plan_line_id": line_id, "plan_id": 900, "fg_sku_name": f"Article {line_id}",
            "bom_id": 77, "planned_qty_kg": 100, "planned_qty_units": 200,
            "plan_status": "planned", "factory": "w202", "entity": "cfpl", "floor1": "sorting",
            "process1": "Sorting", "rm_fingerprint": "almond", "jc_count": 0, "jc_started": 0,
            "has_cards": False, "projection_id": 41000001 if waiting else None,
            "waiting_for_so": waiting}


@pytest.mark.asyncio
async def test_the_merge_check_does_not_offer_a_line_waiting_for_an_so():
    conn = _MergeConn([_merge_row(1, False), _merge_row(2, True), _merge_row(3, False)])
    out = await plan_v2.validate_process_merge(conn, [900])
    assert "AS waiting_for_so" in conn.sql[0]
    bad = {i["plan_line_id"]: i["reason"] for i in out["ineligible"]}
    assert 2 in bad and "projection" in bad[2] and "SO" in bad[2]
    grouped = {m["plan_line_id"] for g in out["groups"] for m in g["members"]}
    assert 2 not in grouped


def test_the_server_checks_for_167_after_its_migrations():
    import inspect
    import app.main as M
    src = inspect.getsource(M)
    assert "probe_schema(" in src
    assert src.index("run_startup_migrations(") < src.index("probe_schema(")
