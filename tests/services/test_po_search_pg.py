"""The PO list's search box (GET /api/v1/po?search=), against a real Postgres.

One box finds a PO by any part of its PO number, its transaction number or one
of its articles (po_line.particulars), whatever the case. Material In and PO
Upload both send it.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own); skipped otherwise. Applying migration 145 also needs the
pg_trgm extension on that server.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.purchase import po_router
from app.modules.purchase.schemas.po_api import PoListResponse

PG_URL = os.environ.get("PO_TEST_PG_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_search"
ADMIN = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[])
MIGRATION_145 = Path(__file__).parents[2] / "app" / "db" / "145_po_search_indexes.sql"

SCHEMA = """
CREATE TABLE po_header (
    transaction_no TEXT PRIMARY KEY, entity TEXT NOT NULL, po_number TEXT, po_date DATE,
    voucher_type TEXT, order_reference_no TEXT, narration TEXT, vendor_supplier_name TEXT,
    supplier_id TEXT, consignee_address TEXT, warehouse TEXT, status TEXT NOT NULL DEFAULT 'pending',
    gross_total NUMERIC, total_amount NUMERIC, sgst_amount NUMERIC, cgst_amount NUMERIC,
    igst_amount NUMERIC, round_off NUMERIC, freight_transport_local NUMERIC, apmc_tax NUMERIC,
    packing_charges NUMERIC, freight_transport_charges NUMERIC, loading_unloading_charges NUMERIC,
    other_charges_non_gst NUMERIC, deleted_at TIMESTAMPTZ);
CREATE TABLE po_line (
    transaction_no TEXT NOT NULL REFERENCES po_header(transaction_no), line_number INT NOT NULL,
    particulars TEXT, PRIMARY KEY (transaction_no, line_number));
CREATE TABLE po_box (
    box_id TEXT PRIMARY KEY, transaction_no TEXT NOT NULL, line_number INT,
    net_weight NUMERIC, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
"""

# txn: (entity, PO number, deleted, articles)
POS = {
    "TR-1001": ("cfpl", "02413", False, ["Medjool Dates Large 5kg", "Almond Californian"]),
    "TR-1002": ("cfpl", "02414", False, ["Cashew W320"]),
    "TR-2001": ("cdpl", "PO/24-25/118", False, ["Medjool Dates Jumbo", "Ajwa Dates"]),
    "TR-3001": ("cfpl", "02499", True, ["Medjool Dates Large 5kg"]),   # deleted
}
LIVE = ["TR-1001", "TR-1002", "TR-2001"]


async def _pool():
    import asyncpg
    return await asyncpg.create_pool(PG_URL, min_size=1, max_size=2,
                                     server_settings={"search_path": f"{SCHEMA_NAME}, public"})


@pytest.fixture
def db(monkeypatch):
    async def setup():
        pool = await _pool()
        try:
            async with pool.acquire() as c:
                await c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}")
                await c.execute(SCHEMA)
                for txn, (entity, po_number, deleted, articles) in POS.items():
                    await c.execute(
                        "INSERT INTO po_header (transaction_no, entity, po_number, po_date, deleted_at) "
                        "VALUES ($1, $2, $3, '2026-11-20', CASE WHEN $4 THEN now() END)",
                        txn, entity, po_number, deleted)
                    for n, particulars in enumerate(articles, 1):
                        await c.execute(
                            "INSERT INTO po_line (transaction_no, line_number, particulars) "
                            "VALUES ($1, $2, $3)", txn, n, particulars)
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


def _found(search: str, **query) -> list[str]:
    return sorted(i.transaction_no for i in _list(search=search, **query).items)


@needs_pg
def test_search_finds_a_po_by_part_of_its_po_number(db):
    assert _found("0241") == ["TR-1001", "TR-1002"]


@needs_pg
def test_search_finds_a_po_by_its_transaction_number(db):
    assert _found("TR-2001") == ["TR-2001"]
    assert _found("2001") == ["TR-2001"]


@needs_pg
def test_search_finds_a_po_by_one_of_its_articles_whatever_the_case(db):
    assert _found("medjool") == ["TR-1001", "TR-2001"]
    assert _found("CASHEW") == ["TR-1002"]


@needs_pg
def test_a_po_with_two_matching_articles_is_listed_and_counted_once(db):
    resp = _list(search="dates")
    assert sorted(i.transaction_no for i in resp.items) == ["TR-1001", "TR-2001"]
    assert resp.total == 2


@needs_pg
def test_search_keeps_the_other_filters(db):
    assert _found("medjool", entity="cfpl") == ["TR-1001"]


@needs_pg
def test_search_leaves_out_deleted_pos(db):
    assert "TR-3001" not in _found("02499") + _found("medjool")


@needs_pg
def test_no_match_lists_nothing(db):
    resp = _list(search="pistachio")
    assert resp.items == [] and resp.total == 0


@needs_pg
@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_search_lists_every_po(db, blank):
    assert _found(blank) == LIVE


# ── Migration 145: trigram indexes for the search ────────────────────────────

def test_migration_145_indexes_the_three_searched_columns():
    sql = re.sub(r"--[^\n]*", "", MIGRATION_145.read_text(encoding="utf-8"))   # statements only
    assert re.search(r"CREATE EXTENSION IF NOT EXISTS pg_trgm", sql)
    for table, column in (("po_header", "po_number"), ("po_header", "transaction_no"),
                          ("po_line", "particulars")):
        assert re.search(
            rf"CREATE INDEX IF NOT EXISTS \w+\s+ON {table} USING gin \({column} gin_trgm_ops\)", sql
        ), (table, column)
    assert "CREATE INDEX" not in sql.replace("CREATE INDEX IF NOT EXISTS", "")
    assert sql.count("BEGIN;") == 1 and sql.count("COMMIT;") == 1


@needs_pg
def test_migration_145_applies_twice_and_serves_the_article_search(db):
    async def go():
        pool = await _pool()
        try:
            async with pool.acquire() as c:
                if not await c.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm')"):
                    pytest.skip("pg_trgm is not available on this Postgres")
                sql = MIGRATION_145.read_text(encoding="utf-8")
                await c.execute(sql)
                await c.execute(sql)                       # a re-run changes nothing
                names = {r["indexname"] for r in await c.fetch(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = $1", SCHEMA_NAME)}
                await c.execute("SET enable_seqscan = off")
                plan = "\n".join(r[0] for r in await c.fetch(
                    "EXPLAIN SELECT transaction_no FROM po_line WHERE particulars ILIKE '%medjool%'"))
                return names, plan
        finally:
            await pool.close()

    names, plan = asyncio.run(go())
    assert {"idx_po_header_po_number_trgm", "idx_po_header_transaction_no_trgm",
            "idx_po_line_particulars_trgm"} <= names
    assert "idx_po_line_particulars_trgm" in plan
    assert _found("medjool") == ["TR-1001", "TR-2001"]
