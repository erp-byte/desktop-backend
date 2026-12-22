"""Merge by the same first process (the suggestion after Create Process Order).

The Merge process button groups products that share a raw material. The
suggestion shown after a process order is created groups products that START
WITH THE SAME PROCESS on the same factory and floor, whatever their raw
materials — twelve kinds of dates, each from its own RM, all "Sorting" on one
floor. validate_process_merge(by="process") makes those groups and
create_merged_process_run accepts them.
"""
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.modules.production import router as R
from app.modules.production.services.plan_v2 import validate_process_merge


def _line(plan_line_id, *, floor="Lower Basement", process="Sorting", rm="ajwa dates", status="approved"):
    return {
        "plan_line_id": plan_line_id, "plan_id": 900 + plan_line_id,
        "fg_sku_name": f"FG {plan_line_id}", "bom_id": 70 + plan_line_id,
        "planned_qty_kg": 100, "planned_qty_units": None,
        "plan_status": status, "factory": "w-202", "entity": "cfpl",
        "floor1": floor.strip().lower(), "process1": process,
        "rm_fingerprint": rm,
        "jc_count": 0, "jc_started": 0, "has_cards": False,
    }


def _step(plan_line_id, process, floor):
    return {"plan_line_id": plan_line_id, "step_order": 1,
            "process_name": process, "stage": process.lower(), "floor": floor}


class FakeConn:
    def __init__(self, lines, steps):
        self.lines, self.steps = lines, steps

    async def fetch(self, sql, *args):
        if "FROM production_plan_step_v2" in sql and "FROM production_plan_line_v2" not in sql:
            return self.steps
        if "FROM bom_process_route" in sql:
            return []
        return self.lines

    async def fetchrow(self, sql, *args):
        return None


def _conn(*lines):
    return FakeConn(list(lines), [_step(l["plan_line_id"], l["process1"], "Lower Basement") for l in lines])


@pytest.mark.asyncio
async def test_same_process_and_floor_group_without_a_shared_rm():
    conn = _conn(_line(1, rm="ajwa dates"), _line(2, rm="mabroom dates"), _line(3, rm="medjool dates"))
    out = await validate_process_merge(conn, [901, 902, 903], by="process")
    assert len(out["groups"]) == 1
    g = out["groups"][0]
    assert {m["plan_line_id"] for m in g["members"]} == {1, 2, 3}
    assert g["key"]["process"] == "Sorting"
    assert g["key"]["floor"] == "Lower Basement"
    assert g["key"]["rm_articles"] == []          # nothing shared, and that is fine
    assert g["total_qty_kg"] == 300
    assert out["ineligible"] == []


@pytest.mark.asyncio
async def test_the_default_rule_still_needs_a_shared_rm():
    conn = _conn(_line(1, rm="ajwa dates"), _line(2, rm="mabroom dates"))
    out = await validate_process_merge(conn, [901, 902])
    assert out["groups"] == []
    assert {i["reason"] for i in out["ineligible"]} == {
        "No other selected product shares its factory + floor + any RM article"}


@pytest.mark.asyncio
async def test_a_different_process_or_floor_is_its_own_group():
    conn = _conn(
        _line(1), _line(2),
        _line(3, process="Roasting"), _line(4, process="roasting "),       # case / spaces ignored
        _line(5, floor="Upper Basement"),                                   # same process, other floor
    )
    out = await validate_process_merge(conn, [901, 902, 903, 904, 905], by="process")
    sets = sorted(sorted(m["plan_line_id"] for m in g["members"]) for g in out["groups"])
    assert sets == [[1, 2], [3, 4]]
    assert [i["plan_line_id"] for i in out["ineligible"]] == [5]
    assert "same first process" in out["ineligible"][0]["reason"]


@pytest.mark.asyncio
async def test_lines_that_start_with_packing_are_not_suggested():
    """Packing is each product's own card: a line whose first process packs
    ("Packaging", "Sorting + Packing") has nothing before it to share."""
    conn = _conn(_line(1, process="Packaging"), _line(2, process="Packing"),
                 _line(3, process="Sorting + Packing"), _line(4, process="Sorting + Packing"))
    out = await validate_process_merge(conn, [901, 902, 903, 904], by="process")
    assert out["groups"] == []
    assert all("packing" in i["reason"] for i in out["ineligible"])


@pytest.mark.asyncio
async def test_shared_rm_is_reported_when_there_is_one():
    conn = _conn(_line(1, rm="cashew 320 | salt"), _line(2, rm="cashew 320 | pepper"))
    out = await validate_process_merge(conn, [901, 902], by="process")
    assert out["groups"][0]["key"]["rm_articles"] == ["cashew 320"]


# ── The merge itself: runs for real up to its first write ───────────────────

USER = SimpleNamespace(is_admin=True, allowed_floors=[], allowed_warehouses=[],
                       role_ids=[1], full_name="Planner", email="", phone="", user_id=7)


class _ReachedWrite(Exception):
    pass


def _member(plan_line_id, *, rm, process="sorting"):
    return {"plan_line_id": plan_line_id, "plan_id": 900, "bom_id": 70 + plan_line_id,
            "fg_sku_name": f"FG {plan_line_id}", "customer_name": None, "planned_qty_kg": 100,
            "planned_qty_units": None, "factory": "w-202", "entity": "cfpl", "entity_raw": "cfpl",
            "warehouse_raw": "W-202", "plan_status": "approved", "floor1": "lower basement",
            "process1": process, "rm_fp": rm, "jc_started": 0, "has_cards": False}


class _MergeConn:
    def __init__(self, members):
        self.members = members
        self.writes: list[str] = []

    def transaction(self):
        class _Tx:
            async def __aenter__(self): return None
            async def __aexit__(self, *exc): return False
        return _Tx()

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        if s.startswith("SELECT DISTINCT p.warehouse"):
            return [{"warehouse": "W-202"}]
        if "FOR UPDATE OF l" in s:
            return self.members
        if s.startswith("SELECT floor FROM job_card_v2"):
            return []
        raise AssertionError(s[:80])

    async def fetchval(self, sql, *args):
        if "jcbc:table" in sql:
            return False
        if "FROM bom_process_route" in sql:
            return None
        raise AssertionError(sql[:80])

    async def execute(self, sql, *args):
        self.writes.append(" ".join(sql.split()))
        raise _ReachedWrite()


class _Pool:
    def __init__(self, conn): self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acq:
            async def __aenter__(self): return conn
            async def __aexit__(self, *exc): return False
        return _Acq()


def _merge(conn, steps=("Sorting",), pkg_process="Packaging"):
    body = R.ProcessMergeCreateRequest(
        plan_line_ids=[1, 2],
        wip_steps=[R.ProcessMergeStepIn(process=p, floor="Lower Basement") for p in steps],
        per_member=[R.ProcessMergeMemberIn(plan_line_id=1, pkg_floor="Lower Basement", pkg_process=pkg_process),
                    R.ProcessMergeMemberIn(plan_line_id=2, pkg_floor="Lower Basement", pkg_process=pkg_process)],
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool(conn))))
    return R.create_merged_process_run_v2(request, body, BackgroundTasks(), user=USER)


@pytest.mark.asyncio
async def test_merge_goes_ahead_on_the_same_process_without_a_shared_rm():
    conn = _MergeConn([_member(1, rm="ajwa dates"), _member(2, rm="mabroom dates")])
    with pytest.raises(_ReachedWrite):
        await _merge(conn)
    assert conn.writes == ["DELETE FROM job_card_v2 WHERE plan_line_id = ANY($1::int[])"]


@pytest.mark.asyncio
async def test_merge_is_refused_with_neither_a_shared_rm_nor_the_same_process():
    conn = _MergeConn([_member(1, rm="ajwa dates"), _member(2, rm="cashew 320", process="roasting")])
    with pytest.raises(HTTPException) as exc:
        await _merge(conn)
    assert exc.value.detail["error"] == "no_common_rm"
    assert "do not start with the same process" in exc.value.detail["message"]
    assert conn.writes == []


@pytest.mark.asyncio
async def test_merge_is_refused_when_a_member_has_no_rm_at_all():
    conn = _MergeConn([_member(1, rm="ajwa dates"), _member(2, rm="")])
    with pytest.raises(HTTPException) as exc:
        await _merge(conn)
    assert exc.value.detail["error"] == "no_common_rm"
    assert conn.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [("Roasting", "Sorting + Packing"), ("Packaging",), ("Roasting", "Flow Wrap")])
async def test_a_packing_step_cannot_be_a_shared_step(steps):
    """Plan 49417334 (21 Dec 2026): "Sorting + Packing" went in as a shared step, so
    the run got that card AND a "Packaging" card per product. Packing is the
    product's own card, named by pkg_process; nothing is written."""
    conn = _MergeConn([_member(1, rm="sunflower seeds"), _member(2, rm="sunflower seeds")])
    with pytest.raises(HTTPException) as exc:
        await _merge(conn, steps=steps)
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "packing_in_shared_steps"
    assert "packing step" in exc.value.detail["message"]
    assert conn.writes == []


@pytest.mark.asyncio
async def test_the_products_own_packing_process_is_its_one_packing_card():
    """Shared Roasting, each product packed as "Sorting + Packing": accepted."""
    conn = _MergeConn([_member(1, rm="sunflower seeds", process="roasting"),
                       _member(2, rm="sunflower seeds", process="roasting")])
    with pytest.raises(_ReachedWrite):
        await _merge(conn, steps=("Roasting",), pkg_process="Sorting + Packing")

