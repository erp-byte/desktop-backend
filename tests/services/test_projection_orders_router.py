"""/api/v1/production/projection-orders and Link SO through the real app, with
the pool stubbed and the token round trip faked (as test_projections_router):
which permission each route asks for, the error envelope, and "not installed"
before migration 167."""
from __future__ import annotations

from decimal import Decimal

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.main import app

SESSION = {
    "user_id": 7, "phone": "9000000000", "full_name": "Planner Pia", "email": None,
    "entity": "cfpl", "role_id": 40, "role_name": "planner", "is_admin": False,
    "role_ids": [40],
}

LINE = {"plan_line_id": 7101, "plan_id": 61000001, "projection_id": 41000001,
        "fg_sku_name": "Almond Classic 500g", "planned_qty_kg": Decimal("100"),
        "planned_qty_units": Decimal("1000"), "linked_so_fulfillment_ids": [],
        "plan_status": "approved", "entity": "cfpl", "projection_customer": "HW Wellness",
        "linked_kg": Decimal("0"), "linked_units": Decimal("0")}


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, *, missing=False, line=None):
        self.missing = missing
        self.line = line or dict(LINE)

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    def _guard(self, sql):
        if self.missing and ("plan_line_so_link" in sql or "projection_id" in sql):
            raise asyncpg.UndefinedTableError('relation "plan_line_so_link" does not exist')

    async def fetchrow(self, sql, *args):
        self._guard(sql)
        s = " ".join(sql.split())
        if "FROM production_plan_line_v2 l" in s:
            return self.line
        if "FROM projection WHERE projection_id" in s:
            return {"projection_id": args[0], "article_name": "Almond Classic 500g"}
        if "FROM bom_header" in s:
            return {"bom_id": 77, "floors": ["Sorting"], "pack_size_kg": Decimal("0.5")}
        return None

    async def fetch(self, sql, *args):
        self._guard(sql)
        s = " ".join(sql.split())
        if "FROM projection p" in s:
            return [{"projection_id": 41000001, "customer_name": "HW Wellness",
                     "article_name": "Almond Classic 500g", "quantity_kg": Decimal("440"),
                     "value_inr": Decimal("352000"), "created_at": None}]
        return []

    async def fetchval(self, sql, *args):
        self._guard(sql)
        # The line's factory, for the factory check.
        return "W-202"

    async def execute(self, sql, *args):
        self._guard(sql)
        return "UPDATE 1"


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acq:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False
        return _Acq()


@pytest.fixture
def client(monkeypatch):
    import app.modules.auth.services.auth_service as auth_service
    import app.modules.auth.services.permission_service as perm_svc

    asked: list[tuple] = []

    async def _validate(_conn, _token):
        return dict(SESSION)

    async def _check(conn, role_ids, is_admin, module, sub_module=None, sub_sub_module=None,
                     action="view", **kw):
        asked.append((module, sub_module, action))
        return module == "production"

    monkeypatch.setattr(auth_service, "validate_session", _validate)
    monkeypatch.setattr(perm_svc, "check_permission", _check)

    def _make(conn):
        app.state.db_pool = _Pool(conn)
        return TestClient(app, headers={"Authorization": "Bearer t"}), asked
    return _make


@pytest.mark.parametrize("method, path, body, action", [
    ("GET", "/api/v1/production/projection-orders", None, "view"),
    ("GET", "/api/v1/production/projection-orders/41000001/bom", None, "view"),
    ("GET", "/api/v1/production/plans-v2/lines/7101/so-candidates", None, "view"),
    ("POST", "/api/v1/production/plans-v2/lines/7101/link-so", {"so_fulfillment_ids": [1]}, "create"),
])
def test_each_route_asks_for_its_permission(client, method, path, body, action):
    c, asked = client(FakeConn())
    res = c.request(method, path, json=body)
    assert ("production", "plans", action) in asked, asked
    # Link SO on a line whose ticked row isn't there is refused, not a 500.
    assert res.status_code in (200, 409), res.text


def test_list_carries_ordered_and_remaining(client):
    c, _ = client(FakeConn())
    res = c.get("/api/v1/production/projection-orders")
    assert res.status_code == 200, res.text
    p = res.json()["projections"][0]
    assert p["projection_id"] == 41000001
    assert p["ordered_kg"] == 0 and p["remaining_kg"] == 440 and p["orders"] == []


def test_bom_has_the_plan_builder_shape(client):
    c, _ = client(FakeConn())
    res = c.get("/api/v1/production/projection-orders/41000001/bom")
    assert res.status_code == 200, res.text
    bom = res.json()["bom"]
    assert bom["bom_id"] == 77 and bom["pack_size_kg"] == 0.5
    assert bom["floors"] == ["Sorting"]
    assert set(bom) >= {"bom_note", "process_routes", "lines"}


def test_link_so_refusal_is_error_and_message(client):
    c, _ = client(FakeConn(line={**LINE, "projection_id": None}))
    res = c.post("/api/v1/production/plans-v2/lines/7101/link-so", json={"so_fulfillment_ids": [1]})
    assert res.status_code == 409
    body = res.json()
    assert body["error"] == "not_a_projection_line" and body["message"]


def test_link_so_needs_rows(client):
    c, _ = client(FakeConn())
    res = c.post("/api/v1/production/plans-v2/lines/7101/link-so", json={"so_fulfillment_ids": []})
    assert res.status_code == 400 and res.json()["error"] == "no_rows"


def test_before_migration_167_routes_say_not_installed(client):
    c, _ = client(FakeConn(missing=True))
    res = c.get("/api/v1/production/plans-v2/lines/7101/so-candidates")
    assert res.status_code == 503
    assert res.json()["error"] == "migration_167_missing"
