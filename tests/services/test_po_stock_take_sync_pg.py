"""Material In -> Stock Take against a real Postgres: the boxes one Save stores go into
Stock Take in the same request, one entry per item, and the box save never fails
because of Stock Take.

The Stock Take ledger itself (transactions_service.create_transaction, tested in
test_stocktake_transactions_live_sql.py) is replaced by a recorder, so these tests
see exactly what would be posted.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops a
schema of its own); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.purchase import router as PR
from app.modules.purchase.services import stock_take_sync as STS

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_stock_take_sync"
TXN = "TR-20261207100000"
DB = Path(__file__).resolve().parents[2] / "app" / "db"
CLERK = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[], full_name="Stores Clerk",
                        email="clerk@example.com", phone=None, user_id=7)

SCHEMA = """
CREATE TABLE po_header (transaction_no TEXT PRIMARY KEY, entity TEXT, po_number TEXT, po_date DATE,
                        warehouse TEXT, status TEXT, consignee_address TEXT, deleted_at TIMESTAMPTZ);
CREATE TABLE po_line (transaction_no TEXT, line_number INT, sku_name TEXT, particulars TEXT,
                      item_type TEXT, item_category TEXT, sub_category TEXT,
                      pack_count NUMERIC, po_weight NUMERIC, PRIMARY KEY (transaction_no, line_number));
CREATE TABLE po_section (transaction_no TEXT, line_number INT, section_number INT, lot_number TEXT,
                         box_count INT, manufacturing_date TEXT, expiry_date TEXT,
                         PRIMARY KEY (transaction_no, line_number, section_number));
CREATE TABLE po_box (box_id TEXT PRIMARY KEY, transaction_no TEXT, line_number INT, box_number INT,
                     net_weight NUMERIC, gross_weight NUMERIC, lot_number TEXT, count INT,
                     created_at TIMESTAMPTZ DEFAULT now(), section_number INT, grn_no TEXT,
                     qc_inspection_id TEXT, stage2_approval_id TEXT);
CREATE TABLE inventory_batch (batch_id TEXT PRIMARY KEY, sku_name TEXT, item_type TEXT, transaction_no TEXT,
                              lot_number TEXT, source TEXT, inward_date DATE, manufacturing_date DATE,
                              expiry_date DATE, original_qty_kg NUMERIC NOT NULL, current_qty_kg NUMERIC,
                              warehouse_id TEXT, floor_id TEXT, entity TEXT,
                              status TEXT DEFAULT 'AVAILABLE', updated_at TIMESTAMPTZ);
CREATE TABLE inventory_event_log (id SERIAL, batch_id TEXT, event_type TEXT, from_status TEXT, to_status TEXT,
                                  quantity_kg NUMERIC, reference_type TEXT, performed_by TEXT, notes TEXT);
CREATE TABLE box_edit_logs (id SERIAL, "timestamp" TIMESTAMPTZ NOT NULL DEFAULT now(), email_id VARCHAR NOT NULL,
                            description TEXT NOT NULL, transaction_no VARCHAR NOT NULL, box_id VARCHAR NOT NULL,
                            field_name VARCHAR NOT NULL, old_value TEXT, new_value TEXT, edited_at TIMESTAMP);
"""


def _with_pool(fn, size=2):
    """Run fn(pool) on a pool of its own: each call gets its own event loop."""
    import asyncpg

    async def go():
        pool = await asyncpg.create_pool(PG_URL, min_size=1, max_size=size,
                                         server_settings={"search_path": SCHEMA_NAME})
        try:
            return await fn(pool)
        finally:
            await pool.close()
    return asyncio.run(go())


class Ledger:
    """Stands in for transactions_service.create_transaction: records each posting."""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail: Exception | None = None
        self.delay = 0.0

    async def __call__(self, conn, payload, *, warehouse, location, created_by, created_by_user_id):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        n = len(self.calls) + 1
        self.calls.append({**payload, "warehouse": warehouse, "location": location,
                           "created_by": created_by, "created_by_user_id": created_by_user_id})
        return {"transaction": {"txn_id": 1000 + n, "txn_code": f"2612070{n}"}}

    def posted(self):
        return [(c["operation"], c["item_name"], c["warehouse"], c["location"], c["units"], c["qty_kg"])
                for c in self.calls]


def _setup(with_147: bool):
    async def setup(pool):
        async with pool.acquire() as c:
            await c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}")
            await c.execute(SCHEMA)
            files = ["128_po_box_request_key.sql", "131_po_box_client_keys.sql"]
            if with_147:
                files.append("147_po_box_stock_take.sql")
            for f in files:
                await c.execute((DB / f).read_text(encoding="utf-8"))
            await c.execute(
                "INSERT INTO po_header VALUES ($1, 'cfpl', 'PO-1', $2, 'W202', 'pending', NULL, NULL)",
                TXN, date(2026, 12, 7))
            await c.execute(
                "INSERT INTO po_line (transaction_no, line_number, sku_name, item_type, item_category, "
                "sub_category, pack_count, po_weight) VALUES "
                "($1, 1, 'Cashew W320', 'RM', 'CASHEW', 'W320', 20, 20), "
                "($1, 2, 'Almonds', 'RM', 'ALMONDS', 'CALIFORNIA', 50, 50)", TXN)
    _with_pool(setup)


def _patch(monkeypatch) -> Ledger:
    ledger = Ledger()
    # Tables live in the test schema; the code checks information_schema /
    # to_regclass by the 'public' schema, so mark those checks as passed.
    monkeypatch.setattr(PR, "_client_keys_ready", True)
    monkeypatch.setattr(PR, "_box_log_ready", True)
    monkeypatch.setattr(PR, "_request_keys_ready", True)
    monkeypatch.setattr(PR, "fetch_po_details", _no_details)
    monkeypatch.setattr(PR, "POHeaderOut", lambda **kw: kw)
    monkeypatch.setattr(STS.transactions_service, "create_transaction", ledger)
    return ledger


@pytest.fixture
def ledger(monkeypatch):
    _setup(with_147=True)
    return _patch(monkeypatch)


@pytest.fixture
def ledger_without_147(monkeypatch):
    _setup(with_147=False)
    return _patch(monkeypatch)


async def _no_details(pool, txns, rows, **kw):
    return [{}]


def _req(pool):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)))


def save_new(*weights, line=1, key="sec-A"):
    """A Save's POST /{txn}/boxes: one new section of boxes on `line`."""
    body = PR.AddSectionsRequest(sections=[PR.SectionInput(
        line_number=line, box_count=len(weights), lot_number="L1", client_key=key,
        boxes=[PR.BoxInput(box_id=f"00000000-{n}", box_number=n, net_weight=w, client_key=f"{key}:{n}")
               for n, w in enumerate(weights, start=1)],
    )])
    return _with_pool(lambda pool: PR.stores_add_boxes(_req(pool), TXN, body, user=CLERK))


def save_edits(line, section, **weights):
    """A Save's PUT /{txn}/boxes: new weights for saved boxes."""
    body = PR.UpdateSectionsRequest(sections=[PR.SectionUpdate(
        line_number=line, section_number=section,
        boxes=[PR.BoxUpdate(box_id=b, net_weight=w) for b, w in weights.items()])])
    return _with_pool(lambda pool: PR.stores_update_boxes(_req(pool), TXN, body, user=CLERK))


def sync():
    return _with_pool(lambda pool: STS.sync_after_save(pool, TXN, CLERK))


def q(sql, *args):
    async def go(pool):
        async with pool.acquire() as c:
            return [dict(r) for r in await c.fetch(sql, *args)]
    return _with_pool(go)


def box_ids():
    return [r["box_id"] for r in q("SELECT box_id FROM po_box ORDER BY box_number")]


def test_a_save_posts_one_addition_per_item(ledger):
    out = save_new(9.5, 9.5, 9.5)
    assert ledger.posted() == [("ADDITION", "CASHEW W320", "W202", "Store", 3, Decimal("28.5"))]
    [call] = ledger.calls
    assert call["reason"] == "Material In PO-1"
    assert call["stock_type"] == "Fresh Stock"
    assert (call["material_type"], call["item_category"], call["item_subcategory"]) == ("RM", "CASHEW", "W320")
    assert (call["created_by"], call["created_by_user_id"]) == ("Stores Clerk", 7)
    assert out["stock_take"] == {"postings": [{
        "operation": "ADDITION", "item_name": "CASHEW W320", "place": "W202 · Store",
        "units": 3, "qty_kg": 28.5, "txn_code": "26120701"}]}
    rows = q("SELECT box_id, warehouse, location, qty_kg, txn_id FROM po_box_stock_take ORDER BY box_id")
    assert [(r["warehouse"], r["location"], r["qty_kg"], r["txn_id"]) for r in rows] == \
        [("W202", "Store", Decimal("9.500"), 1001)] * 3
    assert sorted(r["box_id"] for r in rows) == sorted(box_ids())


def test_two_items_in_one_save_get_one_addition_each(ledger):
    save_new(9.5, 10)
    save_new(25, line=2, key="sec-B")
    assert ledger.posted() == [("ADDITION", "CASHEW W320", "W202", "Store", 2, Decimal("19.5")),
                               ("ADDITION", "ALMONDS", "W202", "Store", 1, Decimal("25"))]


def test_saving_again_posts_nothing(ledger):
    save_new(9.5, 9.5)
    assert sync() == {"postings": []}
    assert len(ledger.calls) == 1


def test_a_weight_edit_takes_out_the_old_and_adds_the_new(ledger):
    save_new(9.5, 9.5)
    first = box_ids()[0]
    out = save_edits(1, 1, **{first: 10.0})
    assert ledger.posted()[1:] == [("SUBTRACTION", "CASHEW W320", "W202", "Store", 1, Decimal("9.500")),
                                   ("ADDITION", "CASHEW W320", "W202", "Store", 1, Decimal("10.0"))]
    assert [p["operation"] for p in out["stock_take"]["postings"]] == ["SUBTRACTION", "ADDITION"]
    assert q("SELECT qty_kg FROM po_box_stock_take WHERE box_id = $1", first) == [{"qty_kg": Decimal("10.000")}]


def test_a_warehouse_change_moves_the_stock(ledger):
    save_new(9.5, 9.5)
    q("UPDATE po_header SET warehouse = 'Savla Bond' RETURNING 1")
    sync()
    assert ledger.posted()[1:] == [("SUBTRACTION", "CASHEW W320", "W202", "Store", 2, Decimal("19.000")),
                                   ("ADDITION", "CASHEW W320", "D514", "Savla Bond", 2, Decimal("19.0"))]


def test_a_deleted_box_is_taken_out(ledger):
    save_new(9.5, 9.5)
    gone = box_ids()[0]
    q("DELETE FROM po_box WHERE box_id = $1 RETURNING 1", gone)
    sync()
    assert ledger.posted()[1:] == [("SUBTRACTION", "CASHEW W320", "W202", "Store", 1, Decimal("9.500"))]
    assert gone not in [r["box_id"] for r in q("SELECT box_id FROM po_box_stock_take")]


def test_old_ims_and_unweighed_boxes_are_not_posted(ledger):
    q("""INSERT INTO po_box (box_id, transaction_no, line_number, section_number, box_number,
                             net_weight, created_at, client_key) VALUES
         ('old', $1, 1, 1, 1, 9, (SELECT started_at FROM po_stock_take_start) - interval '1 day', NULL),
         ('ims', $1, 1, 1, 2, 9, now(), 'ims:cfpl:inward:box:5'),
         ('unweighed', $1, 1, 1, 3, NULL, now(), NULL),
         ('zero', $1, 1, 1, 4, 0, now(), NULL),
         ('new', $1, 1, 1, 5, 9, now(), NULL)
       RETURNING 1""", TXN)
    sync()
    assert ledger.posted() == [("ADDITION", "CASHEW W320", "W202", "Store", 1, Decimal("9"))]
    assert [r["box_id"] for r in q("SELECT box_id FROM po_box_stock_take")] == ["new"]


def test_a_po_without_a_known_warehouse_posts_nothing(ledger):
    q("UPDATE po_header SET warehouse = NULL RETURNING 1")
    out = save_new(9.5)
    assert out["stock_take"] == {"skipped": "no_warehouse"}
    q("UPDATE po_header SET warehouse = 'Nowhere' RETURNING 1")
    assert sync() == {"skipped": "unknown_warehouse", "warehouse": "Nowhere"}
    assert ledger.calls == []
    assert len(box_ids()) == 1


def test_a_po_with_no_boxes_reports_nothing_even_without_a_warehouse(ledger):
    q("UPDATE po_header SET warehouse = NULL RETURNING 1")
    assert sync() == {"postings": []}


def test_without_migration_147_the_save_works_as_before(ledger_without_147):
    out = save_new(9.5, 9.5)
    assert out["stock_take"] == {"skipped": "not_set_up"}
    assert len(box_ids()) == 2
    assert ledger_without_147.calls == []


def test_a_stock_take_failure_never_fails_the_save(ledger):
    ledger.fail = RuntimeError("ledger is down")
    out = save_new(9.5, 9.5)
    assert out["stock_take"] == {"error": "ledger is down"}
    assert len(box_ids()) == 2
    assert q("SELECT count(*) AS n FROM po_box_stock_take") == [{"n": 0}]
    ledger.fail = None
    sync()                                  # the next Save posts what was missed
    assert ledger.posted() == [("ADDITION", "CASHEW W320", "W202", "Store", 2, Decimal("19.0"))]


def test_two_syncs_at_once_post_each_box_once(ledger):
    q("""INSERT INTO po_box (box_id, transaction_no, line_number, section_number, box_number, net_weight)
         VALUES ('a', $1, 1, 1, 1, 9), ('b', $1, 1, 1, 2, 9) RETURNING 1""", TXN)
    ledger.delay = 0.3

    async def both(pool):
        return await asyncio.gather(STS.sync_after_save(pool, TXN, CLERK),
                                    STS.sync_after_save(pool, TXN, CLERK))
    results = _with_pool(both, size=3)
    assert ledger.posted() == [("ADDITION", "CASHEW W320", "W202", "Store", 2, Decimal("18"))]
    assert sorted(len(r["postings"]) for r in results) == [0, 1]
