"""Customer Returns: a warehouse-locked reader's list and export are narrowed to
their own factory units; admins and unlocked users read everything. No database."""
import asyncio
from types import SimpleNamespace

from app.core.sites import scope_keys
from app.modules.customer_returns import router
from app.modules.customer_returns.services import query_service


class _Conn:
    def __init__(self):
        self.calls = []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return 0

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


def _user(**over):
    return SimpleNamespace(**{"is_admin": False, "allowed_warehouses": [], **over})


def test_read_scope():
    assert router._read_scope(_user(is_admin=True, allowed_warehouses=["H60"])) is None
    assert router._read_scope(_user()) is None
    assert router._read_scope(_user(allowed_warehouses=["H60", "W202"])) == ["H60", "W202"]


def test_list_is_narrowed_to_the_readers_units():
    conn = _Conn()
    asyncio.run(query_service.list_crs(conn, company="CFPL", page=1, per_page=10,
                                       within_units=["H60"]))
    count_sql, count_args = conn.calls[0]
    assert count_args == (scope_keys(["H60"]),)
    assert "h.factory_unit" in count_sql and "$1::text[]" in count_sql
    assert "H60" in count_args[0]


def test_the_lock_is_added_to_a_factory_unit_filter_not_replaced_by_it():
    conn = _Conn()
    asyncio.run(query_service.list_crs(conn, company="CFPL", page=1, per_page=10,
                                       factory_unit="W-202", within_units=["H60"]))
    sql, args = conn.calls[0]
    assert args == (scope_keys("W-202"), scope_keys(["H60"]))
    assert "$1::text[]" in sql and "$2::text[]" in sql


def test_no_lock_no_clause():
    conn = _Conn()
    asyncio.run(query_service.list_crs(conn, company="CFPL", page=1, per_page=10))
    assert conn.calls[0][1] == ()


def test_export_is_narrowed_too():
    conn = _Conn()
    asyncio.run(query_service.export_cr_records(conn, company="CDPL", within_units=["A185"]))
    sql, args = conn.calls[0]
    assert args == (scope_keys(["A185"]),)
    assert "$1::text[]" in sql
