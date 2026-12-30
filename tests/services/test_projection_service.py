"""projection_service against a scripted fake connection: what a projection is
saved with, what is refused, how the list searches. The SQL runs for real only
on a database."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.modules.projections.services import projection_service as svc

AT = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)


class User:
    full_name, phone, user_id = "Sales Sona", "9000000000", 7


def _article(**over):
    row = {"sku_id": 501, "particulars": "  Almond Classic 500g ", "item_type": "fg"}
    row.update(over)
    return row


def _projection(**over):
    row = {"projection_id": 41000001, "customer_name": "HW Wellness", "sku_id": 501,
           "article_name": "Almond Classic 500g", "item_type": "fg",
           "quantity_kg": Decimal("440.000"), "value_inr": Decimal("352000.00"),
           "created_by": "Sales Sona", "created_at": AT, "updated_by": None, "updated_at": None}
    row.update(over)
    return row


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, *, article="auto", projection="auto", rows=None, summary=None,
                 articles=None, orders=None):
        self.article = _article() if article == "auto" else article
        # The live process orders made against the projection (projection_orders).
        self.orders = orders or {"plan_ids": [], "ordered_kg": Decimal("0")}
        self.projection = _projection() if projection == "auto" else projection
        self.rows = rows if rows is not None else [_projection()]
        self.summary = summary or {"total": 1, "quantity_kg": Decimal("440.000"),
                                   "value_inr": Decimal("352000.00")}
        self.articles = articles if articles is not None else []
        self.writes: list[tuple[str, tuple]] = []
        self.reads: list[tuple[str, tuple]] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    async def fetchrow(self, sql, *args):
        s = " ".join(sql.split())
        if s.startswith("SELECT sku_id, particulars, item_type FROM all_sku WHERE sku_id"):
            self.reads.append((s, args))
            return self.article
        if s.startswith("INSERT INTO projection"):
            self.writes.append((s, args))
            return _projection(projection_id=args[0], customer_name=args[1], sku_id=args[2],
                               article_name=args[3], item_type=args[4], quantity_kg=args[5],
                               value_inr=args[6], created_by=args[7])
        if s.startswith("UPDATE projection SET customer_name"):
            self.writes.append((s, args))
            if self.projection is None:
                return None
            return _projection(projection_id=args[0], customer_name=args[1], sku_id=args[2],
                               article_name=args[3], item_type=args[4], quantity_kg=args[5],
                               value_inr=args[6], updated_by=args[7], updated_at=AT)
        if s.startswith("UPDATE projection SET deleted_at"):
            self.writes.append((s, args))
            return None if self.projection is None else {"projection_id": args[0]}
        if s.startswith("SELECT projection_id, customer_name") and "WHERE projection_id = $1" in s:
            self.reads.append((s, args))
            return self.projection
        if s.startswith("SELECT COUNT(*) AS total"):
            self.reads.append((s, args))
            return self.summary
        if s.startswith("SELECT sku_id, quantity_kg FROM projection"):
            self.reads.append((s, args))
            return None if self.projection is None else {
                "sku_id": self.projection["sku_id"], "quantity_kg": self.projection["quantity_kg"]}
        if "FROM production_plan_line_v2" in s:
            self.reads.append((s, args))
            return self.orders
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        self.reads.append((s, args))
        if s.startswith("SELECT projection_id, customer_name") and "FROM projection" in s:
            return self.rows
        if s.startswith("SELECT sku_id, particulars, item_type, item_group, sub_group FROM all_sku"):
            return self.articles
        raise AssertionError(f"unexpected fetch: {s[:90]}")


def run(coro):
    return asyncio.run(coro)


def refused(coro_or_fn, code):
    with pytest.raises(svc.ProjectionError) as info:
        if asyncio.iscoroutine(coro_or_fn):
            run(coro_or_fn)
        else:
            coro_or_fn()
    assert info.value.error == code, info.value.message
    return info.value


# ── The id ──────────────────────────────────────────────────────────────────

def test_the_id_is_always_eight_digits(monkeypatch):
    monkeypatch.setattr(svc, "new_short_time_id", lambda: 87654321)
    assert svc.new_projection_id() == 87654321
    # The last 8 digits of the clock can start with 0: moved up, still 8 digits.
    monkeypatch.setattr(svc, "new_short_time_id", lambda: 1234567)
    assert svc.new_projection_id() == 11234567
    monkeypatch.setattr(svc, "new_short_time_id", lambda: 0)
    assert svc.new_projection_id() == 10000000


# ── What is typed ───────────────────────────────────────────────────────────

def test_the_customer_name_is_trimmed_and_its_spaces_folded():
    assert svc.read_customer("  HW   Wellness  Pvt ") == "HW Wellness Pvt"


def test_a_blank_or_too_long_customer_name_is_refused():
    refused(lambda: svc.read_customer("   "), "customer_required")
    refused(lambda: svc.read_customer(None), "customer_required")
    refused(lambda: svc.read_customer("x" * (svc.MAX_CUSTOMER_NAME + 1)), "customer_too_long")


def test_the_quantity_is_kg_rounded_to_the_gram():
    assert svc.read_quantity(" 12.3456 ") == Decimal("12.346")
    assert svc.read_quantity(440) == Decimal("440.000")


@pytest.mark.parametrize("bad", ["0", "-1", "0.0004", "abc", "", "NaN", "inf", True])
def test_a_quantity_that_is_not_more_than_zero_is_refused(bad):
    refused(lambda: svc.read_quantity(bad), "invalid_quantity")


def test_a_huge_quantity_is_refused():
    refused(lambda: svc.read_quantity("1e30"), "invalid_quantity")


def test_the_value_is_rupees_rounded_to_the_paisa_and_zero_is_allowed():
    assert svc.read_value("1500.555") == Decimal("1500.56")
    assert svc.read_value(0) == Decimal("0.00")


@pytest.mark.parametrize("bad", ["-0.01", "abc", "", "1e30", False])
def test_a_negative_or_non_number_value_is_refused(bad):
    refused(lambda: svc.read_value(bad), "invalid_value")


# ── Create ──────────────────────────────────────────────────────────────────

def test_create_saves_the_masters_article_name_and_who_made_it(monkeypatch):
    monkeypatch.setattr(svc, "new_short_time_id", lambda: 76543210)
    conn = FakeConn()
    out = run(svc.create_projection(conn, User(), customer_name=" HW  Wellness ", sku_id=501,
                                    quantity_kg="440", value_inr="352000"))
    sql, args = conn.writes[0]
    assert sql.startswith("INSERT INTO projection")
    assert args == (76543210, "HW Wellness", 501, "Almond Classic 500g", "fg",
                    Decimal("440.000"), Decimal("352000.00"), "Sales Sona", 7)
    assert out["projection_id"] == 76543210
    assert out["quantity_kg"] == 440.0 and out["value_inr"] == 352000.0
    assert out["created_at"] == AT.isoformat()


def test_create_refuses_an_article_not_in_the_master():
    conn = FakeConn(article=None)
    refused(svc.create_projection(conn, User(), customer_name="HW", sku_id=999,
                                  quantity_kg="1", value_inr="1"), "article_not_found")
    assert conn.writes == []


def test_create_refuses_an_sfg_article():
    conn = FakeConn(article=_article(item_type="SFG"))
    refused(svc.create_projection(conn, User(), customer_name="HW", sku_id=501,
                                  quantity_kg="1", value_inr="1"), "article_not_found")
    assert conn.writes == []


@pytest.mark.parametrize("bad", [0, -3, "501", None, True])
def test_create_refuses_a_bad_article_id_without_reading_the_master(bad):
    conn = FakeConn()
    refused(svc.create_projection(conn, User(), customer_name="HW", sku_id=bad,
                                  quantity_kg="1", value_inr="1"), "article_required")
    assert conn.reads == [] and conn.writes == []


def test_create_checks_the_numbers_before_writing():
    conn = FakeConn()
    refused(svc.create_projection(conn, User(), customer_name="HW", sku_id=501,
                                  quantity_kg="0", value_inr="1"), "invalid_quantity")
    assert conn.writes == []


# ── Read, update, delete ────────────────────────────────────────────────────

def test_get_reads_only_a_projection_that_is_not_deleted():
    conn = FakeConn()
    out = run(svc.get_projection(conn, 41000001))
    assert out["projection_id"] == 41000001
    sql, args = conn.reads[0]
    assert "deleted_at IS NULL" in sql and args == (41000001,)


def test_get_of_a_missing_projection_is_404():
    err = refused(svc.get_projection(FakeConn(projection=None), 41000009), "projection_not_found")
    assert err.status == 404


def test_update_replaces_the_four_fields_and_records_who_changed_it():
    conn = FakeConn(article=_article(sku_id=777, particulars="Cashew W320 1kg", item_type="rm"))
    out = run(svc.update_projection(conn, User(), 41000001, customer_name="Del Monte",
                                    sku_id=777, quantity_kg="25.5", value_inr="21250.5"))
    sql, args = conn.writes[0]
    assert "WHERE projection_id = $1 AND deleted_at IS NULL" in sql
    assert "updated_at = now()" in sql
    assert args == (41000001, "Del Monte", 777, "Cashew W320 1kg", "rm",
                    Decimal("25.500"), Decimal("21250.50"), "Sales Sona", 7)
    assert out["article_name"] == "Cashew W320 1kg" and out["updated_by"] == "Sales Sona"


def test_update_of_a_missing_or_deleted_projection_is_404():
    err = refused(svc.update_projection(FakeConn(projection=None), User(), 41000009,
                                        customer_name="HW", sku_id=501, quantity_kg="1",
                                        value_inr="1"), "projection_not_found")
    assert err.status == 404


def test_delete_is_soft_and_names_who_deleted_it():
    conn = FakeConn()
    out = run(svc.delete_projection(conn, User(), 41000001))
    sql, args = conn.writes[0]
    assert sql.startswith("UPDATE projection SET deleted_at = now()")
    assert "AND deleted_at IS NULL" in sql
    assert args == (41000001, "Sales Sona", 7)
    assert out == {"deleted": 41000001}


def test_deleting_twice_is_404():
    refused(svc.delete_projection(FakeConn(projection=None), User(), 41000001),
            "projection_not_found")


# ── The list ────────────────────────────────────────────────────────────────

def test_the_list_leaves_out_deleted_rows_and_totals_the_whole_match():
    conn = FakeConn()
    out = run(svc.list_projections(conn))
    count_sql, count_args = conn.reads[0]
    list_sql, list_args = conn.reads[1]
    assert "deleted_at IS NULL" in count_sql and "deleted_at IS NULL" in list_sql
    assert count_args == () and list_args == (50, 0)
    assert out["total"] == 1
    assert out["totals"] == {"quantity_kg": 440.0, "value_inr": 352000.0}
    assert out["projections"][0]["value_inr"] == 352000.0


def test_the_list_search_matches_id_customer_or_article_with_like_signs_escaped():
    conn = FakeConn()
    run(svc.list_projections(conn, search="  hw_  well%  ", page=3, page_size=20))
    count_sql, count_args = conn.reads[0]
    list_sql, list_args = conn.reads[1]
    assert count_args == ("%hw\\_%well\\%%",)
    assert list_args == ("%hw\\_%well\\%%", 20, 40)
    for needle in ("projection_id::text", "customer_name", "article_name"):
        assert needle in count_sql and needle in list_sql


def test_the_page_size_is_capped():
    conn = FakeConn()
    out = run(svc.list_projections(conn, page=0, page_size=10_000))
    assert out["page"] == 1 and out["page_size"] == svc.MAX_PAGE_SIZE


# ── The article picker ──────────────────────────────────────────────────────

def test_a_blank_article_search_asks_nothing():
    conn = FakeConn()
    assert run(svc.search_articles(conn, "   ")) == []
    assert conn.reads == []


def test_the_article_search_is_ranked_short_and_leaves_out_sfg():
    conn = FakeConn(articles=[{"sku_id": 501, "particulars": "Almond Classic 500g",
                               "item_type": "fg", "item_group": "Almond", "sub_group": None}])
    out = run(svc.search_articles(conn, "  almond   500 "))
    sql, args = conn.reads[0]
    assert args == ("%almond%500%", "almond 500%", svc.ARTICLE_LIMIT)
    assert "'sfg'" in sql and "LIMIT $3" in sql
    assert out == [{"sku_id": 501, "particulars": "Almond Classic 500g", "item_type": "fg",
                    "item_group": "Almond", "sub_group": None}]


# ── Guards while process orders are live (projection_orders) ────────────────

def _orders(*plan_ids, kg="300.000"):
    return {"plan_ids": list(plan_ids), "ordered_kg": Decimal(kg)}


def _lock_then_orders(conn):
    """The projection row is locked before its orders are read."""
    sqls = [sql for sql, _ in conn.reads]
    lock = next(i for i, q in enumerate(sqls) if q.startswith("SELECT sku_id, quantity_kg FROM projection"))
    orders = next(i for i, q in enumerate(sqls) if "FROM production_plan_line_v2" in q)
    assert sqls[lock].endswith("FOR UPDATE") and lock < orders


def test_delete_refused_with_live_orders():
    conn = FakeConn(orders=_orders(9001, 9002))
    err = refused(svc.delete_projection(conn, User(), 41000001), "projection_has_orders")
    assert err.status == 409
    assert err.message == ("Projection 41000001 has live process orders (9001, 9002). "
                           "Cancel them before deleting it.")
    assert err.details["plan_ids"] == [9001, 9002]
    assert conn.writes == []
    _lock_then_orders(conn)


def test_quantity_below_ordered_refused():
    conn = FakeConn(orders=_orders(9001, kg="300.000"))
    err = refused(svc.update_projection(conn, User(), 41000001, customer_name="HW Wellness",
                                        sku_id=501, quantity_kg="299.999", value_inr="1"),
                  "below_ordered")
    assert err.status == 409
    assert err.message == ("300 kg of this projection is already in process orders, so its "
                           "quantity can't go below that.")
    assert conn.writes == []
    _lock_then_orders(conn)


def test_quantity_down_to_exactly_the_ordered_kg_saves():
    conn = FakeConn(orders=_orders(9001, kg="300.000"))
    run(svc.update_projection(conn, User(), 41000001, customer_name="HW Wellness", sku_id=501,
                              quantity_kg="300", value_inr="1"))
    assert len(conn.writes) == 1


def test_article_change_refused_with_orders():
    conn = FakeConn(article=_article(sku_id=777, particulars="Cashew W320 1kg"),
                    orders=_orders(9001, kg="10.000"))
    err = refused(svc.update_projection(conn, User(), 41000001, customer_name="HW Wellness",
                                        sku_id=777, quantity_kg="440", value_inr="1"),
                  "article_has_orders")
    assert err.status == 409
    assert err.message == "This projection has live process orders, so its article can't change."
    assert conn.writes == []


def test_edit_without_orders_still_saves():
    conn = FakeConn(article=_article(sku_id=777, particulars="Cashew W320 1kg"))
    out = run(svc.update_projection(conn, User(), 41000001, customer_name="HW Wellness",
                                    sku_id=777, quantity_kg="1", value_inr="1"))
    assert len(conn.writes) == 1 and out["sku_id"] == 777


def test_the_live_orders_read_leaves_out_cancelled_plans_and_parses():
    sql = " ".join(svc._LIVE_ORDERS_SQL.split())
    assert "l.projection_id = $1" in sql and "p.status <> 'cancelled'" in sql
    pglast = pytest.importorskip("pglast")
    for q in (svc._LOCK_SQL, svc._LIVE_ORDERS_SQL):
        pglast.parse_sql(q)
