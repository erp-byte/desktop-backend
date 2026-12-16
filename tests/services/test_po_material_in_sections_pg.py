"""Material In's sections through GET /api/v1/po, against a real Postgres.

A PO stays in the Site / Pending section, tagged with its receiving status,
until the whole order is in (status fully or extra received); only then does it
move to Completed. Completed lists the PO whose last box came in most recently
first.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import inspect
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.modules.purchase import po_router
from app.modules.purchase.schemas.po_api import PoListResponse
from app.modules.purchase.services import po_site_scope

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_mi_sections"
ADMIN = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[])
W202_USER = SimpleNamespace(is_admin=False, allowed_warehouses=["W202"], role_ids=[7])
W202 = "W-202(A), MIDC,, TTC Industrial Area, Khairne"
ELSEWHERE = "Savla Cold Storage, Turbhe"          # names no plant
A185 = "A-185 , MIDC TTC Industrial Area,, Khairane"

SCHEMA = """
CREATE TABLE po_header (
    transaction_no TEXT PRIMARY KEY, entity TEXT NOT NULL, po_number TEXT, po_date DATE,
    voucher_type TEXT, order_reference_no TEXT, narration TEXT, vendor_supplier_name TEXT,
    supplier_id TEXT, consignee_address TEXT, warehouse TEXT, status TEXT NOT NULL DEFAULT 'pending',
    gross_total NUMERIC, total_amount NUMERIC, sgst_amount NUMERIC, cgst_amount NUMERIC,
    igst_amount NUMERIC, round_off NUMERIC, freight_transport_local NUMERIC, apmc_tax NUMERIC,
    packing_charges NUMERIC, freight_transport_charges NUMERIC, loading_unloading_charges NUMERIC,
    other_charges_non_gst NUMERIC, deleted_at TIMESTAMPTZ);
CREATE TABLE po_box (
    box_id TEXT PRIMARY KEY, transaction_no TEXT NOT NULL, line_number INT,
    net_weight NUMERIC, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE auth_role (role_id INT PRIMARY KEY, role_name TEXT NOT NULL);
INSERT INTO auth_role VALUES (7, 'store_head'), (8, 'purchase_manager');
"""


def _at(day: int, hour: int = 10) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


# txn: (status, consignee address, PO date, times its boxes were entered)
POS = {
    "TR-A": ("pending",            W202,      date(2026, 11, 21), []),
    "TR-B": ("partially received", W202,      date(2026, 11, 19), [_at(20)]),
    "TR-C": ("fully received",     W202,      date(2026, 11, 20), [_at(10), _at(12)]),
    "TR-D": ("extra received",     ELSEWHERE, date(2026, 11, 2),  [_at(25)]),
    "TR-E": ("partially received", ELSEWHERE, date(2026, 11, 22), [_at(26)]),
    "TR-F": ("pending",            ELSEWHERE, date(2026, 11, 23), []),
    "TR-G": ("fully received",     W202,      date(2026, 11, 1),  [_at(18), _at(17)]),
    # Says fully received but has no box: never counts as completed.
    "TR-H": ("fully received",     W202,      date(2026, 11, 3),  []),
}


async def _pool():
    import asyncpg
    return await asyncpg.create_pool(PG_URL, min_size=1, max_size=2,
                                     server_settings={"search_path": SCHEMA_NAME})


@pytest.fixture(autouse=True)
def db(monkeypatch):
    async def setup():
        pool = await _pool()
        try:
            async with pool.acquire() as c:
                await c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}")
                await c.execute(SCHEMA)
                for txn, (status, address, po_date, boxes) in POS.items():
                    await c.execute(
                        "INSERT INTO po_header (transaction_no, entity, po_number, po_date, status, "
                        "consignee_address) VALUES ($1, 'cfpl', $1, $2, $3, $4)",
                        txn, po_date, status, address)
                    for n, at in enumerate(boxes, 1):
                        await c.execute(
                            "INSERT INTO po_box (box_id, transaction_no, line_number, net_weight, created_at) "
                            "VALUES ($1, $2, 1, 10, $3)", f"{txn}-{n}", txn, at)
        finally:
            await pool.close()

    asyncio.run(setup())

    async def every_entity(request, user):
        return None

    async def no_hidden_sites(pool, user):
        return []

    monkeypatch.setattr(po_router, "_allowed_entities_for", every_entity)
    monkeypatch.setattr(po_router, "hidden_sites_for", no_hidden_sites)
    yield
    async def teardown():
        pool = await _pool()
        try:
            await pool.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE")
        finally:
            await pool.close()
    asyncio.run(teardown())


def _list(user=ADMIN, **query) -> PoListResponse:
    """GET /api/v1/po with the endpoint's defaults, validated as its
    response_model validates it."""
    async def go():
        pool = await _pool()
        try:
            args = {name: getattr(p.default, "default", p.default)
                    for name, p in inspect.signature(po_router.list_pos).parameters.items()
                    if name not in ("request", "user")}
            args.update(query)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)))
            return PoListResponse(**await po_router.list_pos(request, user=user, **args))
        finally:
            await pool.close()
    return asyncio.run(go())


def _txns(resp: PoListResponse) -> list[str]:
    return [i.transaction_no for i in resp.items]


def test_a_partly_received_po_stays_in_its_site_section():
    assert sorted(_txns(_list(section="site", site="W202"))) == ["TR-A", "TR-B", "TR-H"]


def test_a_partly_received_po_elsewhere_stays_pending():
    assert sorted(_txns(_list(section="pending", site="W202"))) == ["TR-E", "TR-F"]


def test_completed_holds_only_fully_or_extra_received_pos():
    assert sorted(_txns(_list(section="completed", site="W202"))) == ["TR-C", "TR-D", "TR-G"]


def test_the_sections_cover_every_po_once():
    seen = [t for s in ("site", "pending", "completed") for t in _txns(_list(section=s, site="W202"))]
    assert sorted(seen) == sorted(POS)


def test_completed_lists_the_latest_received_first():
    resp = _list(section="completed", site="W202", sort="last_received_at:desc")
    assert _txns(resp) == ["TR-D", "TR-G", "TR-C"]          # last box: 25, 18, 12 Nov
    got = {i.transaction_no: i.last_received_at for i in resp.items}
    assert datetime.fromisoformat(got["TR-G"].replace("Z", "+00:00")) == _at(18)


def test_completed_by_inward_date_the_first_box():
    resp = _list(section="completed", site="W202", sort="first_received_at:asc")
    assert _txns(resp) == ["TR-C", "TR-G", "TR-D"]          # first boxes: 10, 17, 25 Nov
    got = {i.transaction_no: i.first_received_at for i in resp.items}
    assert datetime.fromisoformat(got["TR-G"].replace("Z", "+00:00")) == _at(17)


def test_a_po_with_no_box_has_no_inward_date():
    got = {i.transaction_no: i.first_received_at for i in _list(section="site", site="W202").items}
    assert got["TR-A"] is None


def test_pos_with_no_box_sort_after_received_ones():
    resp = _list(section="site", site="W202", sort="last_received_at:desc")
    assert _txns(resp)[0] == "TR-B"
    assert resp.items[0].last_received_at is not None
    assert all(i.last_received_at is None for i in resp.items[1:])


def test_the_default_order_is_still_po_date_newest_first():
    assert _txns(_list(section="completed", site="W202")) == ["TR-C", "TR-D", "TR-G"]


def test_each_row_carries_its_receiving_status():
    statuses = {i.transaction_no: i.status for i in _list(section="site", site="W202").items}
    assert statuses["TR-B"] == "partially received"
    assert statuses["TR-A"] == "pending"


def test_the_count_matches_the_section():
    resp = _list(section="completed", site="W202", page_size=2)
    assert resp.total == 3 and len(resp.items) == 2 and resp.total_pages == 2


def _add_po(txn: str, status: str, address: str, boxes: list[datetime]) -> None:
    async def go():
        pool = await _pool()
        try:
            await pool.execute(
                "INSERT INTO po_header (transaction_no, entity, po_number, po_date, status, "
                "consignee_address) VALUES ($1, 'cfpl', $1, $2, $3, $4)",
                txn, date(2026, 11, 5), status, address)
            for n, at in enumerate(boxes, 1):
                await pool.execute(
                    "INSERT INTO po_box (box_id, transaction_no, line_number, net_weight, created_at) "
                    "VALUES ($1, $2, 1, 10, $3)", f"{txn}-{n}", txn, at)
        finally:
            await pool.close()
    asyncio.run(go())


def test_a_no_po_entry_counts_as_received():
    """An IMS entry copied with no PO (scratch/ims_boxes_to_erp.py --no-po) holds
    boxes that already came in: Completed, tagged NO PO, never Site / Pending."""
    _add_po("NOPO-CFPL-TR-1", "NO PO", W202, [_at(14)])
    completed = {i.transaction_no: i.status for i in _list(section="completed", site="W202").items}
    assert completed["NOPO-CFPL-TR-1"] == "NO PO"
    for section in ("site", "pending"):
        assert "NOPO-CFPL-TR-1" not in _txns(_list(section=section, site="W202"))


def test_a_no_po_entry_with_no_box_is_not_completed():
    _add_po("NOPO-CFPL-TR-2", "NO PO", W202, [])
    assert "NOPO-CFPL-TR-2" not in _txns(_list(section="completed", site="W202"))


# ── Every location's POs, the user's own first (all_sites) ──────────────────

@pytest.fixture
def other_site_pos(monkeypatch):
    """Two A185 POs, newer than every other one, and the real site scope."""
    monkeypatch.setattr(po_router, "hidden_sites_for", po_site_scope.hidden_sites_for)

    async def add():
        pool = await _pool()
        try:
            await pool.execute(
                "INSERT INTO po_header (transaction_no, entity, po_number, po_date, status, consignee_address) "
                "VALUES ('TR-X', 'cfpl', 'TR-X', '2026-11-30', 'pending', $1), "
                "       ('TR-Y', 'cfpl', 'TR-Y', '2026-11-29', 'fully received', $1)", A185)
            await pool.execute(
                "INSERT INTO po_box (box_id, transaction_no, line_number, net_weight, created_at) "
                "VALUES ('TR-Y-1', 'TR-Y', 1, 10, $1)", _at(30))
        finally:
            await pool.close()
    asyncio.run(add())


def test_pending_shows_another_warehouses_pos_after_the_users_own(other_site_pos):
    resp = _list(W202_USER, section="pending", site="W202", all_sites=True)
    assert _txns(resp) == ["TR-F", "TR-E", "TR-X"]          # TR-X has the newest PO date
    assert resp.total == 3


def test_completed_shows_another_warehouses_pos_after_the_users_own(other_site_pos):
    resp = _list(W202_USER, section="completed", site="W202", all_sites=True, sort="last_received_at:desc")
    assert _txns(resp) == ["TR-D", "TR-G", "TR-C", "TR-Y"]  # TR-Y's box is the latest


def test_the_users_own_pos_come_first_across_pages(other_site_pos):
    q = dict(section="completed", site="W202", all_sites=True, sort="last_received_at:desc", page_size=3)
    assert _txns(_list(W202_USER, page=1, **q)) == ["TR-D", "TR-G", "TR-C"]
    assert _txns(_list(W202_USER, page=2, **q)) == ["TR-Y"]


def test_the_users_own_pos_come_first_under_a_picked_sort(other_site_pos):
    resp = _list(W202_USER, section="pending", site="W202", all_sites=True, sort="po_date:asc")
    assert _txns(resp) == ["TR-E", "TR-F", "TR-X"]


def test_the_users_site_section_holds_only_their_site(other_site_pos):
    resp = _list(W202_USER, section="site", site="W202", all_sites=True)
    assert sorted(_txns(resp)) == ["TR-A", "TR-B", "TR-H"]


def test_another_warehouses_pos_are_marked(other_site_pos):
    rows = _list(W202_USER, all_sites=True).items
    assert {i.transaction_no for i in rows if i.other_site} == {"TR-X", "TR-Y"}
    assert len(rows) == len(POS) + 2


def test_other_lists_still_leave_out_another_warehouses_pos(other_site_pos):
    assert sorted(_txns(_list(W202_USER))) == sorted(POS)


@pytest.mark.parametrize("user", [
    ADMIN,
    SimpleNamespace(is_admin=False, allowed_warehouses=[], role_ids=[7]),
    SimpleNamespace(is_admin=False, allowed_warehouses=["W202"], role_ids=[8]),
], ids=["admin", "no warehouse lock", "purchase team"])
def test_a_user_of_every_site_keeps_the_plain_order(other_site_pos, user):
    resp = _list(user, section="pending", site="W202", all_sites=True)
    assert _txns(resp) == ["TR-X", "TR-F", "TR-E"]
    assert not any(i.other_site for i in resp.items)


# ── The site is the Warehouse the inward is booked to ───────────────────────

@pytest.fixture
def booked_pos(monkeypatch):
    """Three partly received POs whose inward Warehouse differs from the
    address, and the real site scope."""
    monkeypatch.setattr(po_router, "hidden_sites_for", po_site_scope.hidden_sites_for)

    async def add():
        pool = await _pool()
        try:
            for txn, address, warehouse in (("TR-K", A185, "W202"),     # addressed A185, received at W202
                                            ("TR-L", W202, "Eskimo"),   # addressed W202, received at Eskimo
                                            ("TR-M", W202, "A-185")):   # addressed W202, received at A185
                await pool.execute(
                    "INSERT INTO po_header (transaction_no, entity, po_number, po_date, status, "
                    "consignee_address, warehouse) "
                    "VALUES ($1, 'cfpl', $1, '2026-11-24', 'partially received', $2, $3)",
                    txn, address, warehouse)
        finally:
            await pool.close()
    asyncio.run(add())


def test_each_row_carries_the_site_its_inward_is_booked_to(booked_pos):
    sites = {i.transaction_no: i.site for i in _list().items}
    assert (sites["TR-K"], sites["TR-L"], sites["TR-M"]) == ("W202", "Eskimo", "A185")
    assert sites["TR-A"] == "W202" and sites["TR-F"] is None   # nothing booked: the address


def test_a_po_booked_to_the_users_warehouse_is_in_their_site_section(booked_pos):
    assert sorted(_txns(_list(section="site", site="W202"))) == ["TR-A", "TR-B", "TR-H", "TR-K"]


def test_a_po_booked_elsewhere_leaves_the_site_section(booked_pos):
    assert sorted(_txns(_list(section="pending", site="W202"))) == ["TR-E", "TR-F", "TR-L", "TR-M"]


def test_a_po_booked_to_another_warehouse_is_view_only_and_last(booked_pos):
    resp = _list(W202_USER, section="pending", site="W202", all_sites=True)
    assert _txns(resp)[-1] == "TR-M"
    assert {i.transaction_no for i in resp.items if i.other_site} == {"TR-M"}
    own = _list(W202_USER, section="site", site="W202", all_sites=True)
    assert "TR-K" in _txns(own) and not any(i.other_site for i in own.items)


def test_other_lists_leave_out_a_po_booked_to_another_warehouse(booked_pos):
    txns = _txns(_list(W202_USER))
    assert "TR-M" not in txns and {"TR-K", "TR-L"} <= set(txns)
