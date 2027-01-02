"""GET /job-cards-v2/accounting-data — the job card list's Excel export reads
the detail + batches of many cards in one call (no per-card round trips, no
500-card page cap), with the same scope checks and cost stripping as
GET /job-cards-v2/{id}. And GET /job-cards-v2/search?limit= lets the export
read past the 1000-row search cap. Real routes, stubbed pool, token and
services; no database."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.services.test_projection_orders_router import _Pool

URL = "/api/v1/production/job-cards-v2/accounting-data"

FLOOR_MANAGER = {
    "user_id": 9, "phone": "9000000009", "full_name": "Floor Fatima", "email": None,
    "entity": "cfpl", "role_id": 55, "role_name": "floor_manager", "is_admin": False,
    "role_ids": [55],
}

CARDS = {
    5001: {"job_card_id": 5001, "factory": "W-202", "floor": "Second Floor",
           "consumption_lines": [{"bom_line_id": 11, "actual_consumed_qty": 1111,
                                  "unit_cost_at_consumption": 212.5}]},
    5002: {"job_card_id": 5002, "factory": "A-185", "floor": "FG Store", "consumption_lines": []},
}
BATCHES = {5001: [{"batch_id": 1, "status": "closed", "input_qty_kg": 1111}], 5002: []}


class _Conn:
    pass


@pytest.fixture
def client(monkeypatch):
    import app.modules.auth.services.auth_service as auth_service
    import app.modules.auth.services.permission_service as perm_svc
    from app.modules.production.services import job_card_batch_v2, job_card_v2

    session = dict(FLOOR_MANAGER)
    read: list[int] = []

    async def _validate(_conn, _token):
        return dict(session)

    async def _check(*a, **kw):
        return True

    async def _detail(conn, job_card_id):
        read.append(job_card_id)
        card = CARDS.get(job_card_id)
        return None if card is None else {**card, "consumption_lines": [dict(x) for x in card["consumption_lines"]]}

    async def _batches(conn, job_card_id):
        return [dict(b) for b in BATCHES.get(job_card_id, [])]

    monkeypatch.setattr(auth_service, "validate_session", _validate)
    monkeypatch.setattr(perm_svc, "check_permission", _check)
    monkeypatch.setattr(job_card_v2, "get_job_card", _detail)
    monkeypatch.setattr(job_card_batch_v2, "list_batches", _batches)
    app.state.db_pool = _Pool(_Conn())

    def _make(**scope):
        session.update(scope)
        return TestClient(app, headers={"Authorization": "Bearer t"}), read
    return _make


def test_gives_each_cards_detail_and_batches_in_the_asked_order(client):
    c, _ = client()
    res = c.get(URL, params={"ids": "5002,5001"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert [x["job_card_id"] for x in body["cards"]] == [5002, 5001]
    first = body["cards"][1]
    assert first["detail"]["consumption_lines"][0]["actual_consumed_qty"] == 1111
    assert first["batches"] == [{"batch_id": 1, "status": "closed", "input_qty_kg": 1111}]
    assert body["missing"] == [] and body["forbidden"] == []


def test_is_not_swallowed_by_the_single_card_route(client):
    # /job-cards-v2/{job_card_id} would answer 422 ("accounting-data" isn't an int).
    c, read = client()
    assert c.get(URL, params={"ids": "5001"}).status_code == 200
    assert read == [5001]


def test_strips_cost_fields_like_the_detail_route(client):
    c, _ = client()
    line = c.get(URL, params={"ids": "5001"}).json()["cards"][0]["detail"]["consumption_lines"][0]
    assert "unit_cost_at_consumption" not in line


def test_a_cost_role_keeps_cost_fields(client):
    c, _ = client(role_name="planner")
    line = c.get(URL, params={"ids": "5001"}).json()["cards"][0]["detail"]["consumption_lines"][0]
    assert line["unit_cost_at_consumption"] == 212.5


def test_an_unknown_card_is_listed_as_missing(client):
    c, _ = client()
    body = c.get(URL, params={"ids": "5001,9999"}).json()
    assert [x["job_card_id"] for x in body["cards"]] == [5001]
    assert body["missing"] == [9999]


def test_a_card_outside_the_users_plant_is_forbidden_and_gives_no_data(client):
    c, _ = client(allowed_warehouses=["W-202"])
    body = c.get(URL, params={"ids": "5001,5002"}).json()
    assert [x["job_card_id"] for x in body["cards"]] == [5001]
    assert body["forbidden"] == [5002]


def test_a_card_outside_the_users_floor_is_forbidden(client):
    c, _ = client(allowed_floors=["Second Floor"])
    body = c.get(URL, params={"ids": "5001,5002"}).json()
    assert [x["job_card_id"] for x in body["cards"]] == [5001]
    assert body["forbidden"] == [5002]


def test_a_repeated_id_is_read_once(client):
    c, read = client()
    body = c.get(URL, params={"ids": "5001, 5001 ,5002"}).json()
    assert [x["job_card_id"] for x in body["cards"]] == [5001, 5002]
    assert read == [5001, 5002]


@pytest.mark.parametrize("ids", ["", "5001,abc", ",", "-3"])
def test_bad_ids_are_a_400(client, ids):
    c, read = client()
    res = c.get(URL, params={"ids": ids})
    assert res.status_code == 400, res.text
    assert read == []


def test_more_than_fifty_ids_is_a_400(client):
    c, read = client()
    res = c.get(URL, params={"ids": ",".join(str(i) for i in range(1, 52))})
    assert res.status_code == 400
    assert "50" in res.text
    assert read == []


# ── /search?limit= ──────────────────────────────────────────────────────────

class _SearchConn:
    def __init__(self, n):
        self.n = n
        self.sql = ""
        self.args: tuple = ()

    async def fetch(self, sql, *args):
        self.sql, self.args = sql, args
        return [{"job_card_id": i} for i in range(1, self.n + 1)]


@pytest.mark.asyncio
async def test_search_keeps_its_1000_cap_by_default():
    from app.modules.production.services.job_card_v2 import search_job_cards
    conn = _SearchConn(1001)
    out = await search_job_cards(conn, q="almond")
    assert out["capped"] is True and out["total"] == 1000 and out["hard_cap"] == 1000
    assert conn.args[-1] == 1001


@pytest.mark.asyncio
async def test_search_reads_up_to_the_asked_limit():
    from app.modules.production.services.job_card_v2 import search_job_cards
    conn = _SearchConn(1500)
    out = await search_job_cards(conn, q="almond", cap=5000)
    assert out["capped"] is False and out["total"] == 1500 and out["hard_cap"] == 5000
    assert conn.args[-1] == 5001


def test_search_route_passes_limit_to_the_service(client, monkeypatch):
    from app.modules.production.services import job_card_v2
    seen: dict = {}

    async def _search(conn, **kw):
        seen.update(kw)
        return {"results": [], "total": 0, "capped": False, "hard_cap": kw.get("cap")}

    monkeypatch.setattr(job_card_v2, "search_job_cards", _search)
    c, _ = client()
    assert c.get("/api/v1/production/job-cards-v2/search", params={"q": "x", "limit": 20000}).status_code == 200
    assert seen["cap"] == 20000
    assert c.get("/api/v1/production/job-cards-v2/search", params={"q": "x"}).status_code == 200
    assert seen["cap"] == 1000
    assert c.get("/api/v1/production/job-cards-v2/search", params={"q": "x", "limit": 20001}).status_code == 422
