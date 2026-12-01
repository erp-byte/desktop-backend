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

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_mi_sections"
ADMIN = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[])
W202 = "W-202(A), MIDC,, TTC Industrial Area, Khairne"
ELSEWHERE = "Savla Cold Storage, Turbhe"          # names no plant

SCHEMA = """
CREATE TABLE po_header (
    transaction_no TEXT PRIMARY KEY, entity TEXT NOT NULL, po_number TEXT, po_date DATE,
    voucher_type TEXT, order_reference_no TEXT, narration TEXT, vendor_supplier_name TEXT,
    supplier_id TEXT, consignee_address TEXT, status TEXT NOT NULL DEFAULT 'pending',
    gross_total NUMERIC, total_amount NUMERIC, sgst_amount NUMERIC, cgst_amount NUMERIC,
    igst_amount NUMERIC, round_off NUMERIC, freight_transport_local NUMERIC, apmc_tax NUMERIC,
    packing_charges NUMERIC, freight_transport_charges NUMERIC, loading_unloading_charges NUMERIC,
    other_charges_non_gst NUMERIC, deleted_at TIMESTAMPTZ);
CREATE TABLE po_box (
    box_id TEXT PRIMARY KEY, transaction_no TEXT NOT NULL, line_number INT,
    net_weight NUMERIC, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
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


def _list(**query) -> PoListResponse:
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
            return PoListResponse(**await po_router.list_pos(request, user=ADMIN, **args))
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
