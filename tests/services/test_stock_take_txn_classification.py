"""A posting's type / group / sub-group, filled from the article master when blank.

29 Dec 2026: Stores' issue postings (floor requisition -> Stock Take) carried the
BOM role 'RM' and no group or sub-group. The W202 Store line they came off then
showed a blank group, the adjust screen sent that blank back on + / -, and the
server refused it with a bare 422 "Request body failed validation".

create_transaction now takes all three from article_classification whenever one
is blank; the console endpoint refuses, naming the article, only when nothing
knows them. Run against a scripted connection: the SQL itself is exercised on the
local copy, not here.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.modules.floor_requisition.services import requisition_service as RS
from app.modules.stock_take import router as R
from app.modules.stock_take.services import transactions_service as T

PUMPKIN = "PUMPKIN SEEDS ROASTED"
CATALOGUE = {"material_type": "fg", "item_category": "seeds", "item_subcategory": "pumpkin"}


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    """Answers each statement by what it reads; records the ledger insert."""

    def __init__(self, *, catalogue=(), ledger=None, entry=None):
        self.catalogue, self.ledger, self.entry = list(catalogue), ledger, entry
        self.inserted: dict | None = None
        self.reads: list[str] = []

    def transaction(self):
        return _Tx()

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        if "FROM all_sku" in s:
            self.reads.append("catalogue")
            assert args == (PUMPKIN,)
            return self.catalogue
        raise AssertionError(f"unexpected fetch: {s[:90]}")

    async def fetchrow(self, sql, *args):
        s = " ".join(sql.split())
        if s.startswith("WITH scoped AS"):
            return {"as_of_date": None, "counted_kg": 0, "net_adjustment_kg": Decimal("-1354")}
        if s.startswith("SELECT BTRIM(material_type)") and "FROM stocktake_transactions" in s:
            self.reads.append("ledger")
            return self.ledger
        if s.startswith("SELECT BTRIM(item_type)") and f"FROM {T.ENTRIES_TABLE}" in s:
            self.reads.append("entry")
            return self.entry
        if s.startswith("INSERT INTO stocktake_transactions"):
            self.inserted = dict(zip(T._INSERT_COLS, args))
            return {**self.inserted, "txn_id": 501, "txn_code": "26122901",
                    "created_at": datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc),
                    "verified": False, "verified_by": None, "verified_at": None}
        if s.startswith(f"INSERT INTO {T.ENTRIES_TABLE}"):
            return {"id": 9, "total_quantity": args[6], "total_weight": args[7], "created_new": True}
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")

    async def execute(self, sql, *args):
        return "UPDATE 1"


def _post(conn, **over):
    """The body the adjust screen sent for the line in the 29 Dec photo."""
    payload = {"item_name": PUMPKIN, "sku_id": None, "is_new_article": False,
               "material_type": "fg", "item_category": "", "item_subcategory": "",
               "stock_type": "Fresh Stock", "units": Decimal("12"), "qty_kg": Decimal("541"),
               "operation": "ADDITION", "reason": "Received From A185", **over}
    return asyncio.run(T.create_transaction(
        conn, payload, warehouse="W202", location="Store",
        created_by="Store S", created_by_user_id=7, require_classified=True))


def _triple(row):
    return {f: row[f] for f in T.CLASS_FIELDS}


# ── the endpoint's body ─────────────────────────────────────────────────────

def test_the_body_from_the_photo_now_passes_validation():
    body = R.TransactionCreate(item_name=PUMPKIN, material_type="fg", item_category="",
                               item_subcategory="", units=12, qty_kg=541,
                               operation="ADDITION", reason="Received From A185",
                               warehouse="W202", location="Store")
    assert body.item_category == "" and body.item_subcategory == ""


def test_the_three_fields_are_still_required_keys():
    with pytest.raises(Exception):
        R.TransactionCreate(item_name=PUMPKIN, units=1, qty_kg=1,
                            operation="ADDITION", reason="x")


# ── create_transaction ──────────────────────────────────────────────────────

def test_a_blank_group_takes_all_three_from_the_article_master():
    conn = FakeConn(catalogue=[CATALOGUE])
    out = _post(conn)
    assert _triple(conn.inserted) == CATALOGUE
    assert conn.reads == ["catalogue"]
    # The posting still lands and reports the line's balance.
    assert out["balance_after_kg"] == pytest.approx(-1354 + 541)


def test_a_mismatched_type_is_replaced_too_so_one_posting_has_one_source():
    # Stores' issue sent the BOM role 'RM' for an fg article.
    conn = FakeConn(catalogue=[CATALOGUE])
    _post(conn, material_type="RM", operation="SUBTRACTION")
    assert _triple(conn.inserted) == CATALOGUE


def test_a_fully_classified_posting_is_left_as_sent_and_reads_nothing():
    conn = FakeConn(catalogue=[{"material_type": "x", "item_category": "y", "item_subcategory": "z"}])
    _post(conn, item_category="seeds", item_subcategory="pumpkin")
    assert _triple(conn.inserted) == CATALOGUE
    assert conn.reads == []


def test_two_master_classifications_fall_back_to_the_last_full_posting():
    other = {"material_type": "rm", "item_category": "seeds", "item_subcategory": "pumpkin"}
    ledger = {"material_type": "fg", "item_category": "seeds", "item_subcategory": "roasted"}
    conn = FakeConn(catalogue=[CATALOGUE, other], ledger=ledger)
    _post(conn)
    assert _triple(conn.inserted) == ledger
    assert conn.reads == ["catalogue", "ledger"]


def test_then_the_last_full_count():
    entry = {"material_type": "fg", "item_category": "seeds", "item_subcategory": "pumpkin"}
    conn = FakeConn(entry=entry)
    _post(conn)
    assert _triple(conn.inserted) == entry
    assert conn.reads == ["catalogue", "ledger", "entry"]


def test_nothing_knows_it_the_console_is_refused_by_name():
    conn = FakeConn()
    with pytest.raises(ValueError) as exc:
        _post(conn)
    msg = str(exc.value)
    assert msg.startswith(f"{PUMPKIN} has no group / sub-group in the article master")
    assert conn.inserted is None


def test_nothing_knows_it_other_callers_still_post():
    conn = FakeConn()
    asyncio.run(T.create_transaction(
        conn, {"item_name": PUMPKIN, "material_type": "RM", "units": 1, "qty_kg": 5,
               "operation": "SUBTRACTION", "reason": "Issued"},
        warehouse="W202", location="Store", created_by="Store S", created_by_user_id=7))
    assert _triple(conn.inserted) == {"material_type": "RM", "item_category": "", "item_subcategory": ""}


# ── Stores' issue ───────────────────────────────────────────────────────────

def test_an_issue_posts_the_articles_own_classification():
    conn = FakeConn(catalogue=[CATALOGUE])
    user = type("U", (), {"full_name": "Store S", "email": "", "phone": "", "user_id": 7})()
    req = {"requisition_id": 87654321, "job_card_id": 12345678, "warehouse": "W202",
           "floor": "First Floor", "material_sku_name": PUMPKIN.title(), "item_type": "RM",
           "issued_unit": "kg", "issued_qty": Decimal("541")}
    out = asyncio.run(RS._reduce_stock_on_issue(conn, user, req))
    assert out["posted"] is True, out
    assert conn.inserted["operation"] == "SUBTRACTION"
    assert (conn.inserted["warehouse"], conn.inserted["location"]) == ("W202", "Store")
    assert _triple(conn.inserted) == CATALOGUE
