"""Material In site scope: a warehouse-locked receiving user doesn't act on POs
for another warehouse -- booked to it on the inward form, or, before anything is
booked, addressed to it; admins, the purchase team (purchase_manager role) and
unlocked users see every PO; POs for no site stay visible."""
import asyncio

import pytest
from fastapi import HTTPException

from app.modules.purchase import router as legacy_router
from app.modules.purchase.services import po_query, po_site_scope
from app.modules.purchase.services.consignee_site import PO_SITE_KEY_SQL
from app.modules.purchase.services.queries import build_where_clause

W202 = "W-202(A), MIDC,, TTC Industrial Area, Khairne,, Navi Mumbai - 400710"
A185 = "A-185 , MIDC TTC Industrial Area,, Khairane, Thane Belapur Road"


class User:
    def __init__(self, *, is_admin=False, warehouses=(), role_ids=(7,)):
        self.is_admin = is_admin
        self.allowed_warehouses = list(warehouses)
        self.role_ids = list(role_ids)


@pytest.fixture
def can_create():
    """Role ids that are purchase_manager (the purchase team)."""
    return PURCHASE_ROLE_IDS


def _hidden(user):
    return asyncio.run(po_site_scope.hidden_sites_for(Pool(None), user))


def test_admin_sees_every_site(can_create):
    assert _hidden(User(is_admin=True, warehouses=["W202"])) == []


def test_user_without_a_warehouse_lock_sees_every_site(can_create):
    assert _hidden(User(warehouses=[])) == []


def test_purchase_team_sees_every_site(can_create):
    can_create.add(7)
    assert _hidden(User(warehouses=["W202"])) == []


def test_receiving_user_is_limited_to_their_warehouse(can_create):
    hidden = _hidden(User(warehouses=["W-202"]))
    assert "W202" not in hidden
    for other in ("A185", "A101", "A68", "F53"):
        assert other in hidden
    assert "WAREHOUSEA185" in hidden          # every spelling of a hidden site


def test_two_warehouses(can_create):
    hidden = _hidden(User(warehouses=["W202", "A185"]))
    assert "W202" not in hidden and "A185" not in hidden and "A68" in hidden


def test_po_hidden_by_its_address_until_a_warehouse_is_booked():
    hidden = ["A185", "A68"]
    assert po_site_scope.po_hidden(None, A185, hidden)
    assert not po_site_scope.po_hidden(None, W202, hidden)
    assert not po_site_scope.po_hidden(None, None, hidden)          # no address: visible
    assert not po_site_scope.po_hidden("", "Plot 12, MIDC", hidden)
    assert not po_site_scope.po_hidden(None, A185, [])


def test_po_hidden_by_the_warehouse_it_is_booked_to():
    hidden = ["A185", "A68", "WAREHOUSEA185"]
    assert not po_site_scope.po_hidden("W202", A185, hidden)        # received at W202
    assert po_site_scope.po_hidden("A-185", W202, hidden)           # received at A185
    assert po_site_scope.po_hidden("Warehouse A185", None, hidden)
    assert not po_site_scope.po_hidden("Eskimo", A185, hidden)      # a cold store: no lock


def test_list_where_leaves_out_hidden_sites():
    where, params = po_query.build_where(
        filters={}, include_deleted=False, entity_scope=None, hidden_sites=["A185", "A68"])
    assert f"NOT COALESCE({PO_SITE_KEY_SQL} = ANY($1::text[]), FALSE)" in where
    assert params == [["A185", "A68"]]


def test_list_where_unscoped_by_default():
    where, _ = po_query.build_where(filters={}, include_deleted=False, entity_scope=None)
    assert PO_SITE_KEY_SQL not in where


def test_legacy_where_leaves_out_hidden_sites():
    where, params = build_where_clause(
        search=None, entity=None, vendor=None, customer=None, date_from=None,
        date_to=None, status=None, warehouse=None, item_category=None,
        sub_category=None, item_type=None, hidden_sites=["A68"])
    assert "regexp_match(h.consignee_address" in where and "h.warehouse" in where
    assert "ANY($1::text[])" in where and params == [["A68"]]


PURCHASE_ROLE_IDS: set[int] = set()


@pytest.fixture(autouse=True)
def _reset_roles():
    PURCHASE_ROLE_IDS.clear()


class Pool:
    def __init__(self, address, warehouse=None):
        self.address = address
        self.warehouse = warehouse

    async def fetchval(self, sql, *args):
        if "FROM auth_role" in sql:
            role_ids, role_name = args
            assert role_name == "purchase_manager"
            return 1 if PURCHASE_ROLE_IDS & set(role_ids) else None
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        assert "warehouse" in sql and "consignee_address" in sql
        return {"warehouse": self.warehouse, "consignee_address": self.address}

    def acquire(self):
        pool = self

        class Acq:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *a):
                return False
        return Acq()


def _assert_visible(address, user, warehouse=None):
    asyncio.run(legacy_router._assert_site_visible(Pool(address, warehouse), user, "TR-1"))


def test_receiving_endpoints_404_another_sites_po(can_create):
    with pytest.raises(HTTPException) as e:
        _assert_visible(A185, User(warehouses=["W202"]))
    assert e.value.status_code == 404


def test_receiving_endpoints_allow_own_and_unaddressed_pos(can_create):
    _assert_visible(W202, User(warehouses=["W202"]))
    _assert_visible(None, User(warehouses=["W202"]))
    _assert_visible(A185, User(is_admin=True))


def test_receiving_endpoints_follow_the_booked_warehouse(can_create):
    _assert_visible(A185, User(warehouses=["W202"]), warehouse="W202")
    with pytest.raises(HTTPException):
        _assert_visible(W202, User(warehouses=["W202"]), warehouse="A185")


def test_receiving_endpoints_use_the_row_they_already_have(can_create):
    header = {"warehouse": "A-185", "consignee_address": W202}
    with pytest.raises(HTTPException):
        asyncio.run(legacy_router._assert_site_visible(Pool(None), User(warehouses=["W202"]), "TR-1", header))
