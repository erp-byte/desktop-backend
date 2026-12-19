"""GET /api/v1/po/{txn}/receipt-summary against a real Postgres: what Material In's
expanded row shows beside the articles -- the Stores team's receiving details and
the net / gross weight of the boxes in.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own, with the tables of app/db/po_schema.sql); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.purchase import po_router
from app.modules.purchase.schemas.po_api import PoIntimationRequest

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_receipt_summary"
ADMIN = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[])
W202_USER = SimpleNamespace(is_admin=False, allowed_warehouses=["W202"], role_ids=[7])
DB = Path(__file__).resolve().parents[2] / "app" / "db"
GRN_AT = datetime(2026, 11, 24, 5, 51, tzinfo=timezone.utc)

ROWS = """
ALTER TABLE po_header ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS supplier_id TEXT, ADD COLUMN IF NOT EXISTS consignee_address TEXT;
INSERT INTO po_header (transaction_no, entity, po_number, warehouse, source_location, invoice_number,
                       vehicle_number, transporter_name, inward_authority, purchased_by)
VALUES ('TR-1', 'cfpl', 'PO-1', 'W202', 'Vashi', 'INV/1', 'MH46BF3335', 'ROAD', 'Stores A185', NULL),
       ('TR-2', 'cfpl', 'PO-2', NULL, NULL, NULL, NULL, NULL, NULL, NULL);
INSERT INTO po_header (transaction_no, entity, po_number, consignee_address)
VALUES ('TR-3', 'cfpl', 'PO-3', 'A-185 , MIDC TTC Industrial Area,, Khairane');
INSERT INTO po_line (transaction_no, line_number, sku_name, pack_count, po_weight)
VALUES ('TR-1', 1, 'Pumpkin Seed', 50, 50), ('TR-1', 2, 'Almonds', 10, 10), ('TR-2', 1, 'Dates', 5, 5),
       ('TR-3', 1, 'Figs', 8, 8);
INSERT INTO po_section (transaction_no, line_number, section_number) VALUES ('TR-1', 1, 1), ('TR-1', 2, 1);
INSERT INTO po_box (box_id, transaction_no, line_number, section_number, box_number, net_weight, gross_weight)
VALUES ('b1', 'TR-1', 1, 1, 1, 25, 25.8), ('b2', 'TR-1', 1, 1, 2, 25, 25.9), ('b3', 'TR-1', 2, 1, 1, 4, NULL);
"""


async def _pool():
    import asyncpg
    return await asyncpg.create_pool(PG_URL, min_size=1, max_size=2,
                                     server_settings={"search_path": SCHEMA_NAME})


@pytest.fixture(autouse=True)
def db(monkeypatch):
    async def run(*sqls):
        pool = await _pool()
        try:
            async with pool.acquire() as c:
                for sql in sqls:
                    await c.execute(sql)
                await c.execute("UPDATE po_header SET system_grn_date = $1, grn_number = 'GRN-9' "
                                "WHERE transaction_no = 'TR-1'", GRN_AT)
        finally:
            await pool.close()

    async def drop():
        pool = await _pool()
        try:
            await pool.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE")
        finally:
            await pool.close()

    asyncio.run(run(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}",
                    (DB / "po_schema.sql").read_text(encoding="utf-8"), ROWS))

    async def every_entity(request, user):
        return None

    async def no_hidden_sites(pool, user):
        return []

    monkeypatch.setattr(po_router, "_allowed_entities_for", every_entity)
    monkeypatch.setattr(po_router, "hidden_sites_for", no_hidden_sites)
    yield
    asyncio.run(drop())


def _call(endpoint, *args, **kwargs):
    async def go():
        pool = await _pool()
        try:
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)))
            return await endpoint(request, *args, **kwargs)
        finally:
            await pool.close()
    return asyncio.run(go())


def _with_pool(fn):
    async def go():
        pool = await _pool()
        try:
            return await fn(pool)
        finally:
            await pool.close()
    return asyncio.run(go())


def _summary(txn: str, user=ADMIN) -> dict:
    return _call(po_router.get_receipt_summary, txn, include_deleted=False, user=user)


def test_the_receiving_details_come_with_the_summary():
    r = _summary("TR-1")["receiving"]
    assert (r["warehouse"], r["source_location"], r["invoice_number"]) == ("W202", "Vashi", "INV/1")
    assert (r["vehicle_number"], r["transporter_name"]) == ("MH46BF3335", "ROAD")
    assert (r["inward_authority"], r["purchased_by"]) == ("Stores A185", None)
    assert (r["grn_number"], r["system_grn_date"]) == ("GRN-9", "2026-11-24T05:51:00Z")
    assert (r["approved_by"], r["approved_at"]) == (None, None)


def test_each_line_carries_its_gross_weight():
    by_line = {l["line_number"]: l for l in _summary("TR-1")["lines"]}
    assert by_line[1]["received_weight"] == 50 and by_line[1]["received_gross_weight"] == 51.7
    assert by_line[2]["received_gross_weight"] is None            # its box records no gross


def test_the_inward_date_is_when_the_first_box_was_entered():
    async def stamp(pool):
        await pool.execute("UPDATE po_box SET created_at = '2026-11-27 10:15+05:30' WHERE box_id = 'b2'")
        await pool.execute("UPDATE po_box SET created_at = '2026-11-28 09:00+05:30' WHERE box_id IN ('b1', 'b3')")
    _with_pool(stamp)
    assert _summary("TR-1")["inward_at"] == "2026-11-27T04:45:00Z"
    assert _summary("TR-2")["inward_at"] is None                  # nothing received yet


def test_each_line_says_whether_a_count_was_entered():
    by_line = {l["line_number"]: l for l in _summary("TR-1")["lines"]}
    assert by_line[1]["count_entered"] is False                   # no Count on its boxes


def test_a_po_with_nothing_received_has_blank_details():
    s = _summary("TR-2")
    assert s["status"] == "pending" and set(s["receiving"].values()) == {None}
    assert s["lines"][0]["received_gross_weight"] is None


# ── Another warehouse's PO: open to look at and to act on (19 Dec 2026) ─────

@pytest.fixture
def a185_hidden(monkeypatch):
    async def hidden(pool, user):
        return [] if user.is_admin else ["A185"]
    monkeypatch.setattr(po_router, "hidden_sites_for", hidden)


def test_another_warehouses_po_can_be_viewed(a185_hidden):
    assert _summary("TR-3", W202_USER)["lines"][0]["sku_name"] == "Figs"
    lines = _call(po_router.get_po_lines, "TR-3", include_deleted=False, user=W202_USER)
    assert [l["sku_name"] for l in lines["lines"]] == ["Figs"]
    header = _call(po_router.get_po, "TR-3", include_deleted=False, user=W202_USER)["header"]
    assert header["consignee_site"] == "A185"


def test_the_intimation_is_sent_for_another_warehouses_po(a185_hidden, monkeypatch):
    sent = {}

    async def record_arrivals(pool, **kw):
        sent["arrival"] = (kw["transaction_no"], [l["sku_name"] for l in kw["lines"]])

    async def send_intimation(pool, **kw):
        sent["message"] = kw["article_names"]
        return {"sent": 1}
    monkeypatch.setattr(po_router.qc_intimation, "record_arrivals", record_arrivals)
    monkeypatch.setattr(po_router.qc_intimation, "send_intimation", send_intimation)
    body = PoIntimationRequest(line_numbers=[1], vehicle_number="MH46BF3335", invoice_no="INV/9")
    assert _call(po_router.send_qc_intimation, "TR-3", body, user=W202_USER) == {"sent": 1}
    assert sent == {"arrival": ("TR-3", ["Figs"]), "message": ["Figs"]}
