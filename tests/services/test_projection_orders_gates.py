"""While a process order made against a projection has no SO, its job cards
print nothing and its Packing card neither opens batches nor takes boxes
(design 4.5). Real routes, stubbed pool and token, services stubbed past the
gate."""
from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.services.test_projection_orders_router import SESSION, _Pool

WAIT = ("This order was made against a projection. Link it to an SO on SO Creation "
        "before printing stickers.")


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class GateConn:
    """Answers the wait probe: the card's output kind, and whether its line
    still waits (projection set, no link rows)."""

    def __init__(self, *, waiting=True, output_kind="SFG"):
        self.waiting = waiting
        self.output_kind = output_kind

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    async def fetchrow(self, sql, *args):
        s = " ".join(sql.split())
        if "FROM job_card_v2 j JOIN production_plan_line_v2 l" in s:
            return ({"projection_id": 41000001, "output_kind": self.output_kind}
                    if self.waiting else None)
        raise AssertionError(f"unexpected fetchrow past the gate: {s[:100]}")

    async def execute(self, sql, *args):
        return "SELECT 1"


@pytest.fixture
def client(monkeypatch):
    import app.modules.auth.services.auth_service as auth_service
    import app.modules.auth.services.permission_service as perm_svc
    from app.modules.production.services import carton_label_service, job_card_batch_v2, job_card_v2, sfg_box_service

    async def _validate(_conn, _token):
        return dict(SESSION)

    async def _check(*a, **kw):
        return True

    reached: list[str] = []

    async def _open_batch(conn, **kw):
        reached.append("open_batch")
        return {"batch_id": 1}

    async def _boxes(conn, *a, **kw):
        reached.append("boxes")
        return {"created": [], "box_ids": []}

    async def _scan(conn, *a, **kw):
        reached.append("scan")
        return {"received": []}

    async def _mint(conn, *a, **kw):
        reached.append("cartons")
        return {"boxes": []}

    async def _start(conn, **kw):
        reached.append("start")
        return {"started": True, "job_card_id": kw.get("job_card_id"), "status": "in_progress"}

    monkeypatch.setattr(auth_service, "validate_session", _validate)
    monkeypatch.setattr(perm_svc, "check_permission", _check)
    monkeypatch.setattr(job_card_batch_v2, "open_batch", _open_batch)
    monkeypatch.setattr(sfg_box_service, "create_wip_boxes", _boxes)
    monkeypatch.setattr(sfg_box_service, "scan_receive_sfg_box", _scan)
    monkeypatch.setattr(carton_label_service, "mint_cartons", _mint)
    monkeypatch.setattr(job_card_v2, "start_job_card", _start)

    def _make(conn):
        app.state.db_pool = _Pool(conn)
        return TestClient(app, headers={"Authorization": "Bearer t"}), reached
    return _make


BOXES = {"boxes": [{"net_weight": 5, "batch_id": 1}]}
CARTONS = {"count": 2, "packets": 10, "batch_no": "B1", "packed_on": "2026-12-30"}
JC = "/api/v1/production/job-cards-v2/5001"


# The Packing card's refusals say what waits: packing, not just stickers.
PACK = ("This order was made against a projection. Link it to an SO on SO Creation "
        "before packing starts.")


def _held(res, message=WAIT):
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["error"] == "projection_not_linked" and body["message"] == message
    assert body["details"]["projection_id"] == 41000001


def test_wip_boxes_refused_while_waiting(client):
    c, reached = client(GateConn())
    _held(c.post(f"{JC}/wip-boxes", json=BOXES))
    assert reached == []


def test_cartons_refused_while_waiting(client):
    c, reached = client(GateConn(output_kind="FG"))
    _held(c.post("/api/v1/production/carton-labels/job-card/5001/cartons", json=CARTONS))
    assert reached == []


def test_packing_batch_open_refused_while_waiting(client):
    c, reached = client(GateConn(output_kind="FG"))
    _held(c.post(f"{JC}/batches/open", json={}), PACK)
    assert reached == []


def test_packing_box_scan_refused_while_waiting(client):
    c, reached = client(GateConn(output_kind="FG"))
    _held(c.post(f"{JC}/scan-sfg-boxes", json={"box_ids": ["48213307-1"]}), PACK)
    assert reached == []


def test_producer_batch_open_not_refused(client):
    c, reached = client(GateConn(output_kind="SFG"))
    res = c.post(f"{JC}/batches/open", json={})
    assert res.status_code == 200, res.text
    assert reached == ["open_batch"]


def test_packing_start_refused_while_waiting(client):
    # START opens the card's first batch itself (start_job_card ->
    # open_batch), so the Packing card's wait has to hold START too.
    c, reached = client(GateConn(output_kind="FG"))
    _held(c.put(f"{JC}/start"), PACK)
    assert reached == []


def test_producer_start_not_refused(client):
    c, reached = client(GateConn(output_kind="SFG"))
    res = c.put(f"{JC}/start")
    assert res.status_code == 200, res.text
    assert reached == ["start"]


def test_linked_order_prints(client):
    c, reached = client(GateConn(waiting=False))
    assert c.post(f"{JC}/wip-boxes", json=BOXES).status_code == 200
    assert reached == ["boxes"]


@pytest.mark.asyncio
async def test_consolidate_refuses_projection_lines():
    from app.modules.production.services import job_card_v2

    class Conn:
        async def fetch(self, sql, *args):
            return [
                {"plan_line_id": 1, "plan_id": 9, "fg_sku_name": "Almond", "bom_id": 77,
                 "customer_name": "A", "planned_qty_kg": 10, "planned_qty_units": 10,
                 "linked_so_fulfillment_ids": [11], "projection_id": None},
                {"plan_line_id": 2, "plan_id": 9, "fg_sku_name": "Almond", "bom_id": 77,
                 "customer_name": "B", "planned_qty_kg": 10, "planned_qty_units": 10,
                 "linked_so_fulfillment_ids": [], "projection_id": 41000001},
            ]

        async def fetchval(self, sql, *args):
            raise AssertionError("refused before counting cards")

    out = await job_card_v2.consolidate_plan_lines_for_merge(Conn(), 1, [2])
    assert out["error"] == "merge_conflict"
    assert "projection" in out["message"]


def test_merged_run_refuses_waiting_lines():
    from app.modules.production.services import job_card_v2
    src = inspect.getsource(job_card_v2.create_merged_process_run)
    assert "line_wait_sql" in src and "waiting_for_so" in src and '"projection_not_linked"' in src


def test_get_job_card_carries_projection_wait():
    from app.modules.production.services import job_card_v2
    src = inspect.getsource(job_card_v2.get_job_card)
    assert "waiting_for_line" in src and '"projection_wait"' in src
