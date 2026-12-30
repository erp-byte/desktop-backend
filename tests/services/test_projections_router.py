"""/api/v1/projections through the real app, with the pool stubbed and the
token round trip faked (the way test_bom_router does it): which permission each
route asks for, the error envelope, and "not installed" before migration 166."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.main import app

BASE = "/api/v1/projections"
AT = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)

SESSION = {
    "user_id": 7, "phone": "9000000000", "full_name": "Sales Sona", "email": None,
    "entity": "cfpl", "role_id": 40, "role_name": "projections", "is_admin": False,
    "role_ids": [40],
}

ROW = {"projection_id": 41000001, "customer_name": "HW Wellness", "sku_id": 501,
       "article_name": "Almond Classic 500g", "item_type": "fg",
       "quantity_kg": Decimal("440.000"), "value_inr": Decimal("352000.00"),
       "created_by": "Sales Sona", "created_at": AT, "updated_by": None, "updated_at": None}


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, *, missing_table=False):
        self.missing_table = missing_table
        self.sql: list[str] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    def _guard(self, sql):
        self.sql.append(" ".join(sql.split()))
        if self.missing_table and "projection" in sql and "all_sku" not in sql:
            raise asyncpg.UndefinedTableError('relation "projection" does not exist')

    async def fetchrow(self, sql, *args):
        self._guard(sql)
        s = " ".join(sql.split())
        if s.startswith("SELECT sku_id, particulars, item_type FROM all_sku"):
            return {"sku_id": args[0], "particulars": "Almond Classic 500g", "item_type": "fg"}
        if s.startswith("SELECT COUNT(*) AS total"):
            return {"total": 1, "quantity_kg": Decimal("440"), "value_inr": Decimal("352000")}
        if s.startswith("UPDATE projection SET deleted_at"):
            return {"projection_id": args[0]}
        if "FROM production_plan_line_v2" in s:     # no live process orders on it
            return {"plan_ids": [], "ordered_kg": Decimal("0")}
        return dict(ROW)

    async def fetch(self, sql, *args):
        self._guard(sql)
        if "FROM all_sku" in sql:
            return [{"sku_id": 501, "particulars": "Almond Classic 500g", "item_type": "fg",
                     "item_group": "Almond", "sub_group": None}]
        return [dict(ROW)]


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
    """(conn) -> (TestClient, asked) where `asked` collects every
    (module, sub_module, action) the permission gate was asked about."""
    import app.modules.auth.services.auth_service as auth_service
    import app.modules.auth.services.permission_service as perm_svc

    asked: list[tuple] = []

    async def _validate(_conn, _token):
        return dict(SESSION)

    async def _check(conn, role_ids, is_admin, module, sub_module=None, sub_sub_module=None,
                     action="view", **kw):
        asked.append((module, sub_module, action))
        return module == "projections"

    monkeypatch.setattr(auth_service, "validate_session", _validate)
    monkeypatch.setattr(perm_svc, "check_permission", _check)

    def _make(conn):
        app.state.db_pool = _Pool(conn)
        # No `with` block: the lifespan would try to reach the real database.
        return TestClient(app, headers={"Authorization": "Bearer t"}), asked
    return _make


BODY = {"customer_name": "HW Wellness", "sku_id": 501, "quantity_kg": "440", "value_inr": 352000}


@pytest.mark.parametrize("method, path, body, action, status", [
    ("GET", BASE, None, "view", 200),
    ("GET", f"{BASE}/articles?q=almond", None, "view", 200),
    ("POST", BASE, BODY, "create", 201),
    ("GET", f"{BASE}/41000001", None, "view", 200),
    ("PUT", f"{BASE}/41000001", BODY, "edit", 200),
    ("DELETE", f"{BASE}/41000001", None, "delete", 200),
])
def test_each_route_asks_for_its_own_permission(client, method, path, body, action, status):
    c, asked = client(FakeConn())
    res = c.request(method, path, json=body)
    assert res.status_code == status, res.text
    assert asked == [("projections", None, action)]


def test_the_article_lookup_is_not_read_as_a_projection_id(client):
    c, _ = client(FakeConn())
    res = c.get(f"{BASE}/articles", params={"q": "almond"})
    assert res.status_code == 200
    assert res.json()["results"][0]["particulars"] == "Almond Classic 500g"


def test_a_list_carries_rows_totals_and_paging(client):
    c, _ = client(FakeConn())
    data = c.get(BASE, params={"search": "hw", "page": 1, "page_size": 20}).json()
    assert data["total"] == 1 and data["page_size"] == 20
    assert data["totals"] == {"quantity_kg": 440.0, "value_inr": 352000.0}
    assert data["projections"][0]["projection_id"] == 41000001


def test_a_refusal_comes_back_as_error_and_message(client):
    c, _ = client(FakeConn())
    res = c.post(BASE, json={**BODY, "quantity_kg": "0"})
    assert res.status_code == 422
    # The app's error handler lifts the router's detail to the top level.
    body = res.json()
    assert body["error"] == "invalid_quantity"
    assert body["message"] == "Quantity must be more than 0 kg."


def test_before_migration_166_the_routes_say_not_installed(client):
    c, _ = client(FakeConn(missing_table=True))
    res = c.get(BASE)
    assert res.status_code == 503
    assert res.json()["error"] == "projections_not_installed"


def test_anonymous_callers_are_refused():
    assert TestClient(app).get(BASE).status_code in (401, 403)


def test_the_router_is_tagged_for_swagger():
    route = next(r for r in app.routes if getattr(r, "path", None) == BASE)
    assert route.tags and route.tags[0].startswith("Projections")
