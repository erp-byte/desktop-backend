"""Material In site scope: which warehouses are outside a locked receiving user's
access -- a PO is another warehouse's when booked to it on the inward form, or,
before anything is booked, addressed to it; admins, the purchase team
(purchase_manager role) and unlocked users have none; POs for no site are
everyone's. The PO lists other than Material In leave those POs out; the
receiving endpoints open every PO (19 Dec 2026)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.modules.purchase import po_router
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


# ── Receiving: a locked user works on every warehouse's PO (19 Dec 2026) ─────
# Material In lists the user's own warehouses' POs first, but any PO can be
# opened, its boxes listed and printed, and its intimation sent.

LOCKED = User(warehouses=["W202"])


class Row(dict):
    """A po_header row: the columns not given are NULL."""
    def __missing__(self, key):
        return None


class HeaderPool(Pool):
    """One PO addressed to `address` (booked to `warehouse`): one article, no boxes."""
    async def fetchrow(self, sql, *args):
        return Row(transaction_no="TR-1", entity="cfpl", po_number="CF/PO/2026-27/00001",
                   vendor_supplier_name="Safal", consignee_address=self.address,
                   warehouse=self.warehouse)

    async def fetchval(self, sql, *args):
        if "FROM po_box" in sql:
            return 0
        return await super().fetchval(sql, *args)

    async def fetch(self, sql, *args):
        if "auth_role_permission" in sql:
            return [{"allowed_entities": None}]
        if "FROM po_line" in sql:
            return [{"line_number": 1, "sku_name": "Cashew 400", "particulars": None}]
        return []


def _request(pool):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)))


ANOTHER_WAREHOUSE = pytest.mark.parametrize(
    "address, warehouse", [(A185, None), (W202, "A-185")],
    ids=["addressed to A185", "booked to A185"])


@ANOTHER_WAREHOUSE
def test_a_locked_user_opens_another_warehouses_po(can_create, monkeypatch, address, warehouse):
    async def details(pool, txns, headers, include_boxes=True):
        return [{"transaction_no": headers[0]["transaction_no"], "entity": headers[0]["entity"]}]
    monkeypatch.setattr(legacy_router, "fetch_po_details", details)
    po = asyncio.run(legacy_router.get_po(
        _request(HeaderPool(address, warehouse)), "TR-1", include_boxes=False, user=LOCKED))
    assert po.transaction_no == "TR-1"


@ANOTHER_WAREHOUSE
def test_a_locked_user_lists_and_prints_another_warehouses_boxes(can_create, address, warehouse):
    request = _request(HeaderPool(address, warehouse))
    page = asyncio.run(legacy_router.list_section_boxes(
        request, "TR-1", line_number=1, section_number=1, page=1, page_size=200, user=LOCKED))
    assert (page.total, page.boxes) == (0, [])
    printed = asyncio.run(legacy_router.list_section_boxes_for_print(
        request, "TR-1", line_number=1, section_number=1, from_box=None, to_box=None,
        limit=20000, user=LOCKED))
    assert (printed.total, printed.boxes) == (0, [])


@ANOTHER_WAREHOUSE
def test_a_locked_user_sends_another_warehouses_intimation(can_create, monkeypatch, address, warehouse):
    sent = {}

    async def record_arrivals(pool, **kw):
        sent["arrival"] = kw["transaction_no"]

    async def send_intimation(pool, **kw):
        sent["message"] = (kw["po_number"], kw["article_names"])
        return {"sent": 1}
    monkeypatch.setattr(po_router.qc_intimation, "record_arrivals", record_arrivals)
    monkeypatch.setattr(po_router.qc_intimation, "send_intimation", send_intimation)
    body = SimpleNamespace(line_numbers=[1], vehicle_number="MH04AB1234", invoice_no="INV-1")
    result = asyncio.run(po_router.send_qc_intimation(
        _request(HeaderPool(address, warehouse)), "TR-1", body, user=LOCKED))
    assert result == {"sent": 1}
    assert sent == {"arrival": "TR-1", "message": ("CF/PO/2026-27/00001", ["Cashew 400"])}
