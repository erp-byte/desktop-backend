"""RM scans look in the ERP's own box tables first, then the other tables.

The IMS inward and bulk-entry boxes were copied onto the ERP purchase orders
(po_box, scratch/ims_boxes_to_erp.py). An IMS sticker's QR still carries the IMS
transaction number, which is not the PO's, so a lookup on po_box by (box id,
transaction) missed the copy and the scan fell through to the IMS row. Both RM
scanners (the job card's Raw Material tab and Stores -> Production Indents ->
Scan) now find the copy from the sticker first: the IMS row the sticker names
gives the copy's key, client_key 'ims:<company>:<inward|bulk>:box:<IMS row id>'.
Only a box with no ERP record goes on to the other tables.
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.modules.floor_requisition.services import box_service as bs
from app.modules.floor_requisition.services import requisition_service as rsvc
from app.modules.production import router as PR
from app.modules.production.services import box_scan_service as bss
from app.modules.production.services import ims_box_copy as ibc


@pytest.fixture(autouse=True)
def _no_indent_side_effects(monkeypatch):
    """The indent / material-received follow-up of a scan has its own tests
    (test_jc_gaps_material.py); these fakes don't model those tables."""
    async def _noop(conn, job_card_id, **kw):
        return None
    monkeypatch.setattr(bss, "after_box_change", _noop)

DATES = "Wet Dates Zahidi"
IMS_LABEL = '{"tx":"TR-20251014120000","bi":"91483060-1"}'


def run(coro):
    return asyncio.run(coro)


def _copy(**over):
    row = {"box_id": "91483060-1", "transaction_no": "TR-PO-77", "lot_number": "L-9",
           "net_weight": Decimal("10.000"), "gross_weight": Decimal("10.400"), "count": 1,
           "sku_name": DATES}
    row.update(over)
    return row


# ── the copy lookup ───────────────────────────────────────────────────────────
IMS_COLS = frozenset({"id", "box_id", "transaction_no", "net_weight"})
PO_COLS = frozenset({"box_id", "transaction_no", "line_number", "client_key"})


def _all_tables():
    out = {t: IMS_COLS for _, _, t in ibc.SOURCES}
    out["po_box"] = PO_COLS
    return out


def test_the_copy_is_found_by_the_ims_row_the_sticker_names():
    sql = " ".join(ibc.plan(_all_tables()).split())
    for co, kind, table in ibc.SOURCES:
        assert (f"SELECT '{co}'::text AS co, '{kind}'::text AS kind, id::text AS id FROM {table} "
                f"WHERE box_id::text = $1 AND transaction_no::text = $2") in sql
    assert "b.client_key = 'ims:' || i.co || ':' || i.kind || ':box:' || i.id" in sql
    # The copy keeps the sticker's id, or 'ims-<company><i|b>-<row id>' when another box had it.
    assert "b.box_id IN ($1, 'ims-' || i.co || left(i.kind, 1) || '-' || i.id)" in sql
    assert "LEFT JOIN po_line l ON l.transaction_no = b.transaction_no AND l.line_number = b.line_number" in sql
    assert sql.endswith("LIMIT 2")


def test_the_sources_are_the_tables_the_copy_was_made_from():
    assert ibc.SOURCES == (("cfpl", "inward", "cfpl_boxes_v2"), ("cfpl", "bulk", "cfpl_bulk_entry_boxes"),
                           ("cdpl", "inward", "cdpl_boxes_v2"), ("cdpl", "bulk", "cdpl_bulk_entry_boxes"))


def test_a_missing_ims_table_is_left_out_of_the_lookup():
    tables = _all_tables()
    del tables["cdpl_bulk_entry_boxes"]
    tables["cdpl_boxes_v2"] = frozenset({"box_id", "transaction_no"})     # no id column
    sql = ibc.plan(tables)
    assert "cfpl_boxes_v2" in sql and "cfpl_bulk_entry_boxes" in sql
    assert "cdpl_" not in sql


@pytest.mark.parametrize("tables", [
    {"po_box": PO_COLS},                                                            # no IMS table
    {**{t: IMS_COLS for _, _, t in ibc.SOURCES}, "po_box": PO_COLS - {"client_key"}},  # migration 131 not applied
    {t: IMS_COLS for _, _, t in ibc.SOURCES},                                       # no po_box
])
def test_nothing_to_look_in_is_no_lookup(tables):
    assert ibc.plan(tables) == ""


class CatalogConn:
    """information_schema from a dict; the planned lookup returns `rows`."""

    def __init__(self, tables, rows=()):
        self.tables, self.rows, self.calls = tables, list(rows), []

    async def fetch(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))
        if "information_schema.columns" in sql:
            return [{"column_name": c} for c in self.tables.get(args[0], ())]
        if sql.lstrip().startswith("WITH ims AS"):
            return self.rows
        raise AssertionError(f"unexpected fetch: {sql[:90]}")


@pytest.fixture(autouse=True)
def _fresh_column_cache():
    from app.modules.production.services import box_identify_service as bis
    bis._COLUMNS.clear()
    yield
    bis._COLUMNS.clear()


def test_find_copies_runs_the_lookup_with_the_sticker_id_and_transaction():
    conn = CatalogConn(_all_tables(), rows=[_copy()])
    assert run(ibc.find_copies(conn, " 91483060-1 ", " TR-20251014120000 ")) == [_copy()]
    sql, args = conn.calls[-1]
    assert sql.startswith("WITH ims AS") and args == ("91483060-1", "TR-20251014120000")


@pytest.mark.parametrize("box_id, tx", [("", "TR-1"), ("91483060-1", None), ("91483060-1", "  "), (None, "TR-1")])
def test_without_both_an_id_and_a_transaction_nothing_is_read(box_id, tx):
    conn = CatalogConn(_all_tables())
    assert run(ibc.find_copies(conn, box_id, tx)) == []
    assert conn.calls == []


def test_without_the_tables_nothing_is_run():
    conn = CatalogConn({"po_box": PO_COLS})
    assert run(ibc.find_copies(conn, "91483060-1", "TR-1")) == []
    assert not any(s.startswith("WITH ims AS") for s, _ in conn.calls)


# ── the job card's Raw Material tab ───────────────────────────────────────────
JC = 75009889


class JobCardConn:
    def __init__(self, *, po=None, sfg=None):
        self.po, self.sfg, self.calls = po, sfg, []

    def _log(self, sql, args):
        s = " ".join(sql.split())
        self.calls.append((s, args))
        return s

    async def fetchval(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT 1 FROM job_card_v2"):
            return 1
        if s.startswith("SELECT to_regclass('floor_requisition_box')"):
            return False                                  # no Stores record in these tests
        if s.startswith("SELECT 1 FROM jc_box_scan"):
            return None
        raise AssertionError(f"unexpected fetchval: {s[:90]}")

    async def fetchrow(self, sql, *args):
        s = self._log(sql, args)
        if s.startswith("SELECT carton_id, fg_sku_name"):
            return self.sfg
        if s.startswith("SELECT b.box_id, b.transaction_no"):
            want_tx = args[1] if len(args) > 1 else None
            return self.po if self.po and (want_tx is None or self.po["transaction_no"] == want_tx) else None
        if s.startswith("INSERT INTO jc_box_scan (job_card_id, batch_id, transaction_no"):
            keys = ("job_card_id", "batch_id", "transaction_no", "box_id", "article", "net_weight",
                    "gross_weight", "count", "scanned_by")
            return dict(zip(keys, args))
        if s.startswith("INSERT INTO jc_box_scan (job_card_id, batch_id, sfg_box_id"):
            keys = ("job_card_id", "batch_id", "sfg_box_id", "article", "net_weight", "gross_weight",
                    "count", "scanned_by")
            return dict(zip(keys, args))
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")

    def ran(self, prefix):
        return [c for c in self.calls if c[0].startswith(prefix)]


def _fake_copies(monkeypatch, module, rows):
    async def fake(conn, box_id, tx):
        fake.seen = (box_id, tx)
        return rows
    fake.seen = None
    monkeypatch.setattr(module, "find_copies", fake)
    return fake


def _fake_identify(monkeypatch, module, result=None):
    async def fake(conn, value):
        fake.seen = value
        return result or {"found": False, "box_id": value}
    fake.seen = None
    monkeypatch.setattr(module, "identify_box", fake)
    return fake


def jc_scan(conn, **kw):
    return run(bss.scan_box(conn, job_card_id=JC, code=kw.pop("code", "91483060-1"),
                            scanned_by="Floor Fay", **kw))


def test_an_ims_sticker_scanned_on_a_job_card_is_recorded_on_its_erp_copy(monkeypatch):
    copies = _fake_copies(monkeypatch, bss, [_copy()])
    ident = _fake_identify(monkeypatch, bss)
    conn = JobCardConn()
    out = jc_scan(conn, transaction_no="TR-20251014120000")
    assert out["scanned"] is True
    scan = out["scan"]
    assert scan["box_id"] == "91483060-1"            # the id on the sticker
    assert scan["transaction_no"] == "TR-PO-77"      # the ERP PO, not the IMS entry
    assert scan["article"] == DATES and scan["net_weight"] == Decimal("10.000")
    assert copies.seen == ("91483060-1", "TR-20251014120000")
    assert ident.seen is None                        # the other tables were not searched


def test_with_a_transaction_the_po_box_is_matched_on_it_first(monkeypatch):
    copies = _fake_copies(monkeypatch, bss, [])
    _fake_identify(monkeypatch, bss)
    po = {"box_id": "91483060-1", "transaction_no": "TR-PO-77", "net_weight": Decimal("9.5"),
          "gross_weight": None, "count": 2, "sku_name": DATES}
    conn = JobCardConn(po=po)
    out = jc_scan(conn, transaction_no="TR-PO-77")
    assert out["scan"]["transaction_no"] == "TR-PO-77"
    assert conn.ran("SELECT b.box_id, b.transaction_no")[0][1] == ("91483060-1", "TR-PO-77")
    assert copies.seen is None                       # an exact hit needs no copy lookup
    assert not conn.ran("SELECT carton_id")


def test_with_a_transaction_the_order_is_po_then_the_copy_then_sfg_then_the_rest(monkeypatch):
    order = []

    async def copies(conn, box_id, tx):
        order.append("copy")
        return []

    async def ident(conn, value):
        order.append("identify")
        ident.seen = value
        return {"found": False, "box_id": value}

    monkeypatch.setattr(bss, "find_copies", copies)
    monkeypatch.setattr(bss, "identify_box", ident)
    conn = JobCardConn()
    out = jc_scan(conn, transaction_no="TR-20251014120000")
    assert out == {"error": "article_required", "code": "91483060-1"}
    tables = [c[0].split()[1] for c in conn.calls if c[0].startswith(("SELECT b.box_id", "SELECT carton_id"))]
    assert tables == ["b.box_id,", "carton_id,"]
    i_po = next(i for i, c in enumerate(conn.calls) if c[0].startswith("SELECT b.box_id"))
    i_sfg = next(i for i, c in enumerate(conn.calls) if c[0].startswith("SELECT carton_id"))
    assert i_po < i_sfg and order == ["copy", "identify"]
    # The other tables get the sticker's transaction too, so they match on it.
    assert json.loads(ident.seen) == {"tx": "TR-20251014120000", "bi": "91483060-1"}


def test_two_erp_copies_of_one_sticker_are_refused_as_ambiguous(monkeypatch):
    _fake_copies(monkeypatch, bss, [_copy(), _copy(box_id="ims-cfpli-7", transaction_no="TR-PO-78")])
    _fake_identify(monkeypatch, bss)
    conn = JobCardConn()
    out = jc_scan(conn, transaction_no="TR-20251014120000")
    assert out == {"error": "ambiguous_box", "code": "91483060-1", "tables": ["po_box"]}
    assert not conn.ran("INSERT")


def test_a_bare_id_is_looked_up_as_before(monkeypatch):
    copies = _fake_copies(monkeypatch, bss, [_copy()])
    ident = _fake_identify(monkeypatch, bss)
    po = {"box_id": "91483060-1", "transaction_no": "TR-PO-77", "net_weight": Decimal("9.5"),
          "gross_weight": None, "count": 2, "sku_name": DATES}
    conn = JobCardConn(po=po)
    out = jc_scan(conn)
    assert out["scan"]["transaction_no"] == "TR-PO-77"
    assert copies.seen is None and ident.seen is None
    first = [c[0] for c in conn.calls if c[0].startswith(("SELECT b.box_id", "SELECT carton_id"))]
    assert first[0].startswith("SELECT carton_id")   # sfg_box, then po_box, as before
    assert conn.ran("SELECT b.box_id, b.transaction_no")[0][1] == ("91483060-1", None)


def test_a_bare_id_found_nowhere_searches_the_other_tables_by_the_id(monkeypatch):
    _fake_copies(monkeypatch, bss, [])
    ident = _fake_identify(monkeypatch, bss)
    jc_scan(JobCardConn(), code="CS-1", article="Almonds")
    assert ident.seen == "CS-1"


def test_the_route_passes_the_sticker_s_transaction_on(monkeypatch):
    seen = {}

    async def fake_scan(conn, **kw):
        seen.update(kw)
        return {"scanned": True, "scan": {}}

    monkeypatch.setattr(bss, "scan_box", fake_scan)

    class _Ctx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=SimpleNamespace(acquire=_Ctx))))
    user = SimpleNamespace(full_name="Floor Fay", phone=None)
    body = PR.BoxScanRequest(code="91483060-1", transaction_no="TR-20251014120000")
    run(PR.create_box_scan(request, JC, body, user=user))
    assert seen["code"] == "91483060-1" and seen["transaction_no"] == "TR-20251014120000"
    assert PR.BoxScanRequest(code="X").transaction_no is None     # an older browser sends none


# ── Stores -> Production Indents -> Scan ──────────────────────────────────────
class StoresConn:
    def __init__(self, *, po=(), sfg=None):
        self.po, self.sfg, self.calls = list(po), sfg, []

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append((s, args))
        if s.startswith("SELECT b.box_id, b.transaction_no"):
            return [r for r in self.po if args[1] is None or r["transaction_no"] == args[1]]
        raise AssertionError(f"unexpected fetch: {s[:90]}")

    async def fetchrow(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append((s, args))
        if s.startswith("SELECT carton_id, fg_sku_name"):
            return self.sfg
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")


def test_an_ims_sticker_scanned_by_stores_is_sent_as_its_erp_copy(monkeypatch):
    copies = _fake_copies(monkeypatch, bs, [_copy()])
    ident = _fake_identify(monkeypatch, bs)
    box = run(bs.resolve_box(StoresConn(), IMS_LABEL))
    assert box == {"box_code": "91483060-1", "box_table": "po_box", "transaction_no": "TR-PO-77",
                   "article": DATES, "lot_number": "L-9", "net_weight": Decimal("10.000"),
                   "gross_weight": Decimal("10.400"), "count": 1}
    assert copies.seen == ("91483060-1", "TR-20251014120000")
    assert ident.seen is None


def test_stores_tries_the_exact_po_box_before_the_copy_and_sfg_after(monkeypatch):
    order = []

    async def copies(conn, box_id, tx):
        order.append(("copy", [c[0].split()[1] for c in conn.calls]))
        return []

    monkeypatch.setattr(bs, "find_copies", copies)
    ident = _fake_identify(monkeypatch, bs)
    with pytest.raises(rsvc.RequisitionError):
        run(bs.resolve_box(StoresConn(), IMS_LABEL))
    # po_box (exact) had been read when the copy was looked for; sfg_box had not.
    assert order == [("copy", ["b.box_id,"])]
    assert ident.seen == IMS_LABEL


def test_two_erp_copies_are_ambiguous_for_stores(monkeypatch):
    _fake_copies(monkeypatch, bs, [_copy(), _copy(box_id="ims-cfpli-7", transaction_no="TR-PO-78")])
    _fake_identify(monkeypatch, bs)
    with pytest.raises(rsvc.RequisitionError) as e:
        run(bs.resolve_box(StoresConn(), IMS_LABEL))
    assert (e.value.status, e.value.error) == (409, "ambiguous_box")


def test_a_bare_id_at_stores_never_looks_for_a_copy(monkeypatch):
    copies = _fake_copies(monkeypatch, bs, [_copy()])
    _fake_identify(monkeypatch, bs, {"found": True, "table": "cfpl_cold_stocks", "box": {
        "box_id": "CS-1", "transaction_no": "CT-3", "item_description": "Almonds",
        "lot_number": None, "net_weight": 20.0, "gross_weight": None, "count": None}})
    box = run(bs.resolve_box(StoresConn(), "CS-1"))
    assert box["box_table"] == "cfpl_cold_stocks" and copies.seen is None
