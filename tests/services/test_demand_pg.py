"""The Demand page's reads against a real Postgres: pending SO lines, Stock Take
Fresh Stock, active BOMs, the SFG map and open POs, end to end through
demand.fetch_demand.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops a
schema of its own); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from datetime import date

import pytest

from app.modules.so.services import demand as D
from app.modules.stock_take.services import latest_stock_service as LS

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "so_demand"

SO_TABLES = """
CREATE TABLE so_header (so_id SERIAL PRIMARY KEY, so_number TEXT, so_date DATE, company TEXT,
                        customer_name TEXT);
CREATE TABLE so_line (so_line_id SERIAL PRIMARY KEY, so_id INT, line_number INT, sku_name TEXT,
                      sales_group TEXT, uom TEXT, quantity NUMERIC, rate_inr NUMERIC,
                      amount_inr NUMERIC, item_type TEXT);
CREATE TABLE so_fulfillment_v2 (so_fulfillment_id SERIAL PRIMARY KEY, so_line_id INT,
                                original_qty_kg NUMERIC);
CREATE TABLE production_plan_v2 (plan_id SERIAL PRIMARY KEY, created_by TEXT, status TEXT);
CREATE TABLE production_plan_line_v2 (plan_line_id SERIAL PRIMARY KEY, plan_id INT,
                                      linked_so_fulfillment_ids INT[]);
CREATE TABLE job_card_v2 (id SERIAL, plan_line_id INT, factory TEXT, floor TEXT, step_number INT,
                          deleted_at TIMESTAMPTZ, status TEXT);
CREATE TABLE bom_header (bom_id SERIAL PRIMARY KEY, fg_sku_name TEXT NOT NULL, entity TEXT,
                         version INT DEFAULT 1, is_active BOOLEAN DEFAULT TRUE);
CREATE TABLE bom_line (bom_line_id SERIAL PRIMARY KEY, bom_id INT, line_number INT,
                       material_sku_name TEXT, item_type TEXT, quantity_per_unit NUMERIC,
                       uom TEXT, loss_pct NUMERIC DEFAULT 0);
CREATE TABLE all_sku (sku_id SERIAL, particulars TEXT, uom NUMERIC, item_type TEXT);
CREATE TABLE po_header (transaction_no TEXT PRIMARY KEY, entity TEXT, po_number TEXT, po_date DATE,
                        vendor_supplier_name TEXT, status TEXT, deleted_at TIMESTAMPTZ);
CREATE TABLE po_line (transaction_no TEXT, line_number INT, sku_name TEXT, po_weight NUMERIC,
                      PRIMARY KEY (transaction_no, line_number));
CREATE TABLE po_box (box_id TEXT PRIMARY KEY, transaction_no TEXT, line_number INT, net_weight NUMERIC);
"""

SFG_TABLE = """
CREATE TABLE sfg_canonical_map (entity TEXT NOT NULL, fg_name TEXT NOT NULL, fg_norm TEXT NOT NULL,
                                fg_salegroup TEXT, case_label TEXT, sfg_name TEXT,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
"""

# Stock Take's two tables, as in test_stock_take_daily_signoff_live_sql.py.
STOCK_TABLES = """
CREATE TABLE new_stock_entries (
    id bigserial PRIMARY KEY, item_name varchar NOT NULL,
    item_type varchar, item_category varchar, item_subcategory varchar,
    warehouse varchar, floor_name varchar,
    total_quantity numeric(10,2) DEFAULT 0, unit_uom numeric(10,3) DEFAULT 0.0,
    total_weight numeric(10,2) NOT NULL DEFAULT 0.0,
    entered_by varchar NOT NULL, entered_by_email varchar, authority varchar NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    stock_type varchar NOT NULL DEFAULT 'Fresh Stock', entry_id varchar,
    status varchar NOT NULL DEFAULT 'submitted', is_checked boolean NOT NULL DEFAULT false,
    verified boolean NOT NULL DEFAULT false, verified_by varchar, verified_at timestamptz,
    remark varchar, edits jsonb, source_kind varchar NOT NULL DEFAULT 'COUNT', movement_id bigint);
CREATE TABLE stocktake_transactions (
    txn_id bigserial PRIMARY KEY, item_name text NOT NULL, sku_id integer,
    is_new_article boolean NOT NULL DEFAULT false,
    material_type text NOT NULL, item_category text NOT NULL, item_subcategory text NOT NULL,
    stock_type text NOT NULL DEFAULT 'Fresh Stock',
    units numeric(15,3) NOT NULL, qty_kg numeric(15,3) NOT NULL,
    operation text NOT NULL, reason text NOT NULL, warehouse text NOT NULL, location text NOT NULL,
    reverses_txn_id bigint, is_reversal boolean NOT NULL DEFAULT false,
    created_by text NOT NULL, created_by_user_id integer,
    created_at timestamptz NOT NULL DEFAULT now(), txn_code text NOT NULL,
    verified boolean NOT NULL DEFAULT false, verified_by text, verified_at timestamptz);
"""

FG = "Cashew Roasted Salted 200g"


def _run(fn):
    import asyncpg

    async def go():
        conn = await asyncpg.connect(PG_URL, server_settings={"search_path": SCHEMA_NAME})
        try:
            return await fn(conn)
        finally:
            await conn.close()
    return asyncio.run(go())


async def _seed(conn, *, sfg=True, stock=True):
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}")
    await conn.execute(SO_TABLES)
    if sfg:
        await conn.execute(SFG_TABLE)
        await conn.execute(
            "INSERT INTO sfg_canonical_map (entity, fg_name, fg_norm, sfg_name) VALUES ('cfpl', $1, $2, $3)",
            FG, D.sfg_norm(FG), "Cashew Roasted Salted Bulk")
    if stock:
        await conn.execute(STOCK_TABLES)
        for name, typ, kg, stock_type in (
                ("CASHEW W 320", "RM", 30, "Fresh Stock"),
                ("CASHEW W 320", "RM", 500, "Off Grade/Rejection"),
                ("CASHEW ROASTED SALTED BULK", "RM", 10, "Fresh Stock"),
                ("ALMONDS 27-30", "RM", 5, "Fresh Stock")):
            await conn.execute(
                "INSERT INTO new_stock_entries (item_name, item_type, item_category, item_subcategory, "
                "warehouse, floor_name, total_weight, entered_by, authority, stock_type, created_at) "
                "VALUES ($1, $2, 'NUTS', 'X', 'W202', 'Store', $3, 'Counter', 'Floor', $4, now() - interval '1 day')",
                name, typ, kg, stock_type)
        # An adjustment after the count: 5 kg of cashew used in production.
        await conn.execute(
            "INSERT INTO stocktake_transactions (item_name, material_type, item_category, item_subcategory, "
            "units, qty_kg, operation, reason, warehouse, location, created_by, txn_code) "
            "VALUES ('CASHEW W 320', 'RM', 'NUTS', 'X', 5, 5, 'SUBTRACTION', 'used', 'W202', 'Store', 'A', 'T1')")

    # A customer SO line, an internal SO line, and an RM sold as is. (Invoices
    # are left out: pending_orders looks for them in the public schema only,
    # and ordered - invoiced is its own concern, tested with it.)
    for so_no, company, customer in (("CF-SO/26-27/1", "CFPL", "Acme Retail"),
                                     ("CF-SO/26-27/2", "CFPL", "Candor Foods Pvt Ltd (Internal SO)"),
                                     ("CD-SO/26-27/1", "CDPL", "Beta Foods")):
        await conn.execute("INSERT INTO so_header (so_number, so_date, company, customer_name) "
                           "VALUES ($1, '2026-12-01', $2, $3)", so_no, company, customer)
    await conn.execute(
        "INSERT INTO so_line (so_id, line_number, sku_name, uom, quantity, item_type) VALUES "
        "(1, 1, $1, 'Pcs', 500, 'FG'), "           # 500 pouches x 0.2 kg
        "(2, 1, $1, 'Pcs', 250, 'FG'), "            # internal: 50 kg
        "(3, 1, 'Almond 27/30', 'Kgs', 40, 'rm')", FG)
    await conn.execute("INSERT INTO so_fulfillment_v2 (so_line_id, original_qty_kg) VALUES "
                       "(1, 100), (2, 50), (3, 40)")

    await conn.execute("INSERT INTO bom_header (fg_sku_name, entity, version, is_active) VALUES "
                       "($1, 'cfpl', 1, TRUE), ($1, 'cfpl', 2, FALSE)", FG)
    await conn.execute("INSERT INTO bom_line (bom_id, line_number, material_sku_name, item_type, "
                       "quantity_per_unit, uom, loss_pct) VALUES "
                       "(1, 1, 'Cashew W320', 'rm', 0.2, 'kg', 0), (1, 2, 'Pouch 200g', 'pm', 1, 'pcs', 0), "
                       "(2, 1, 'Cashew W320', 'rm', 9, 'kg', 0)")
    await conn.execute("INSERT INTO all_sku (particulars, uom, item_type) VALUES ($1, 0.2, 'fg'), "
                       "('Cashew W320', NULL, 'rm')", FG)

    await conn.execute(
        "INSERT INTO po_header VALUES "
        "('TR-1', 'cfpl', 'CF/PO/1', '2026-12-02', 'Nut Traders', 'partially received', NULL), "
        "('TR-2', 'cfpl', 'CF/PO/2', '2026-12-02', 'Nut Traders', 'fully received', NULL), "
        "('TR-3', 'cfpl', 'CF/PO/3', '2026-12-02', 'Nut Traders', 'pending', now()), "
        "('TR-4', 'cdpl', 'CD/PO/1', '2026-12-03', 'Dry Fruit Co', 'pending', NULL)")
    await conn.execute(
        "INSERT INTO po_line VALUES ('TR-1', 1, 'Cashew W320', 40), ('TR-2', 1, 'Cashew W320', 99), "
        "('TR-3', 1, 'Cashew W320', 99), ('TR-4', 1, 'Almond 27/30', 20)")
    await conn.execute("INSERT INTO po_box VALUES ('B1', 'TR-1', 1, 15), ('B2', 'TR-1', 1, 10)")


def _material(out, name):
    return next(m for m in out["materials"] if m["name"] == name)


# What fetch_item_totals returns for the seeded stock (checked against the real
# query in the first test, where the server can run it).
SEEDED_STOCK = [{"name": "CASHEW W 320", "type": "RM", "kg": 25.0},
                {"name": "CASHEW ROASTED SALTED BULK", "type": "RM", "kg": 10.0},
                {"name": "ALMONDS 27-30", "type": "RM", "kg": 5.0}]


@pytest.fixture
def seeded_stock(monkeypatch):
    """Stock Take's query needs the IST zone, which some throwaway servers lack
    (pgserver's Windows build ships no time-zone files); the chain tests stand
    in its answer so they run everywhere."""
    async def fake(conn):
        has_table = await conn.fetchval("SELECT to_regclass('new_stock_entries')")
        return [dict(r) for r in SEEDED_STOCK] if has_table else None
    monkeypatch.setattr(LS, "fetch_item_totals", fake)


async def _has_ist(conn) -> bool:
    try:
        await conn.fetchval("SELECT now() AT TIME ZONE 'Asia/Kolkata'")
        return True
    except Exception:
        return False


def test_fresh_stock_totals_net_adjustments_and_leave_off_grade_out():
    async def go(conn):
        if not await _has_ist(conn):
            return None
        await _seed(conn)
        return await LS.fetch_item_totals(conn)
    got = _run(go)
    if got is None:
        pytest.skip("this Postgres has no 'Asia/Kolkata' time zone data")
    totals = {(r["name"], r["type"]): r["kg"] for r in got}
    assert totals == {("CASHEW W 320", "RM"): 25, ("CASHEW ROASTED SALTED BULK", "RM"): 10,
                      ("ALMONDS 27-30", "RM"): 5}


def test_stock_totals_are_none_without_the_stock_take_tables():
    async def go(conn):
        await _seed(conn, stock=False)
        return await LS.fetch_item_totals(conn)
    assert _run(go) is None


def test_the_whole_chain_for_all_sos(seeded_stock):
    async def go(conn):
        await _seed(conn)
        return await D.fetch_demand(conn, company="", so_type="all")
    out = _run(go)
    # FG: 500 pouches pending (100 kg); the internal SO's 50 kg is the same
    # demand, so the larger, 100 kg, counts; 10 kg SFG in stock -> 90 kg to
    # make = 450 pouches x 0.2 kg (the active BOM, per pouch since
    # all_sku.uom is 0.2) = 90 kg cashew.
    fg = next(f for f in out["fgs"] if f["name"] == FG)
    assert (fg["pending_kg"], fg["sfg"]["used_kg"], fg["to_make_kg"]) == (100, 10, 90)
    assert (fg["bom"]["bom_id"], fg["bom"]["basis"]) == (1, "units")
    cashew = _material(out, "Cashew W320")
    # Stock 30 - 5 used = 25; on order: TR-1 40 - 25 received = 15 (fully
    # received and deleted POs left out).
    assert (cashew["needed_kg"], cashew["in_stock_kg"], cashew["on_order_kg"], cashew["to_order_kg"]) == \
        (90, 25, 15, 50)
    almond = _material(out, "Almond 27/30")
    assert (almond["needed_kg"], almond["in_stock_kg"], almond["on_order_kg"], almond["to_order_kg"]) == \
        (40, 5, 20, 15)
    assert out["summary"]["sfg_map"] is True
    assert out["notes"] == [D._CHAIN_NOTE]


def test_company_and_so_type_narrow_the_demand_and_the_pos(seeded_stock):
    async def go(conn):
        await _seed(conn)
        return (await D.fetch_demand(conn, company="CFPL", so_type="customer"),
                await D.fetch_demand(conn, company="CDPL", so_type="all"))
    cfpl, cdpl = _run(go)
    assert [f["name"] for f in cfpl["fgs"]] == [FG]
    assert _material(cfpl, "Cashew W320")["needed_kg"] == 90     # 100 kg - 10 kg SFG
    assert [m["name"] for m in cdpl["materials"]] == ["Almond 27/30"]
    assert _material(cdpl, "Almond 27/30")["on_order_kg"] == 20


def test_missing_sfg_map_and_stock_tables_are_notes_not_errors(seeded_stock):
    async def go(conn):
        await _seed(conn, sfg=False, stock=False)
        return await D.fetch_demand(conn, company="", so_type="all")
    out = _run(go)
    assert out["summary"]["sfg_map"] is False
    assert len(out["notes"]) == 3                    # the chain note + the two missing tables
    assert _material(out, "Cashew W320")["in_stock_kg"] == 0


def test_all_sku_types_decide_what_is_made_in_house(seeded_stock):
    """Cashew W320 has a BOM of its own here. Typed rm in all_sku it is bought
    and stays an RM to order; typed sfg it is made in-house, so its own RM is
    what is needed instead."""
    async def go(conn):
        await _seed(conn)
        await conn.execute("INSERT INTO bom_header (fg_sku_name, entity, version, is_active) "
                           "VALUES ('Cashew W320', 'cfpl', 1, TRUE)")
        await conn.execute("INSERT INTO bom_line (bom_id, line_number, material_sku_name, item_type, "
                           "quantity_per_unit, uom, loss_pct) VALUES (3, 1, 'Raw Cashew', 'rm', 1.25, 'kg', 0)")
        bought = await D.fetch_demand(conn, company="CFPL", so_type="all")
        await conn.execute("UPDATE all_sku SET item_type = 'sfg' WHERE particulars = 'Cashew W320'")
        made = await D.fetch_demand(conn, company="CFPL", so_type="all")
        return bought, made
    bought, made = _run(go)
    assert _material(bought, "Cashew W320")["needed_kg"] == 90
    assert all(m["name"] != "Raw Cashew" for m in bought["materials"])
    assert all(m["name"] != "Cashew W320" for m in made["materials"])
    # 90 kg of cashew to make, less its 25 kg in stock, x 1.25 kg raw per kg.
    assert _material(made, "Raw Cashew")["needed_kg"] == 81.25
