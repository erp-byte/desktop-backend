"""Saved invoices pick up SOs that reach the ERP after them.

An invoice is tied to its SO (and each item to an SO line) when the Sales
Register is saved. An SO uploaded later, or an SO whose lines were re-created
by an update (so_line_id goes NULL on delete), used to stay "not dispatched"
until the invoice file was saved again. link_saved_invoices fills those empty
links after every SO change, the same way the invoice upload matches, and
never changes a link that is already there.
"""
import asyncio

from app.modules.so import router as so_router
from app.modules.so.services.sales_invoices import link_saved_invoices


class _Conn:
    """A tiny sales_invoice / sales_invoice_line / so_header / so_line store.

    invoices: {invoice_no: {"so_number", "reference", "lines": {line_no: [particulars, so_line_id]}}}
    sos:      {so_number: (so_id, [(so_line_id, sku_name)])}
    """

    def __init__(self, invoices, sos, tables=True):
        self.invoices = invoices
        self.sos = sos
        self.tables = tables
        self.writes: list[tuple[str, list]] = []

    def transaction(self):
        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False
        return _Tx()

    async def fetchval(self, sql, *args):
        assert "to_regclass" in sql
        return self.tables

    async def fetch(self, sql, *args):
        if "FROM sales_invoice i" in sql:
            # Invoices with no SO that quote a reference (all their lines),
            # and linked invoices with an item on no SO line (those items).
            out = []
            for no, inv in sorted(self.invoices.items()):
                if inv["so_number"] is None and (inv["reference"] or "").strip():
                    rows = [(ln, p) for ln, (p, sl) in sorted(inv["lines"].items()) if sl is None] or [(None, None)]
                elif inv["so_number"] is not None:
                    rows = [(ln, p) for ln, (p, sl) in sorted(inv["lines"].items()) if sl is None]
                else:
                    rows = []
                out += [{"invoice_no": no, "so_number": inv["so_number"], "reference": inv["reference"],
                         "line_no": ln, "particulars": p} for ln, p in rows]
            return out
        if "FROM so_header" in sql:
            return [{"so_id": sid, "so_number": no} for no, (sid, _) in self.sos.items()
                    if no.strip().upper() in args[0]]
        if "FROM so_line" in sql:
            return [{"so_id": sid, "so_line_id": lid, "sku_name": name}
                    for sid, lines in self.sos.values() if sid in args[0] for lid, name in lines]
        raise AssertionError(f"unexpected query: {sql}")

    async def execute(self, sql, *args):
        raise AssertionError(f"unexpected execute: {sql}")

    async def executemany(self, sql, rows):
        rows = list(rows)
        self.writes.append((sql, rows))
        for row in rows:
            if "UPDATE sales_invoice_line" in sql:
                no, line_no, so_line_id = row
                if self.invoices[no]["lines"][line_no][1] is None:
                    self.invoices[no]["lines"][line_no][1] = so_line_id
            elif "UPDATE sales_invoice " in sql:
                no, so_number = row
                if self.invoices[no]["so_number"] is None:
                    self.invoices[no]["so_number"] = so_number
            else:
                raise AssertionError(f"unexpected write: {sql}")


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


def _link(conn):
    return asyncio.run(link_saved_invoices(_Pool(conn)))


def test_an_so_uploaded_after_its_invoice_picks_the_invoice_up():
    conn = _Conn(
        invoices={"CND/26-27/6400": {"so_number": None, "reference": " 50033210097019 ",
                                     "lines": {1: ["Nutworks Cashew 200g", None], 2: ["Smoked Almonds", None]}}},
        sos={"50033210097019": (7, [(701, "NUTWORKS CASHEW 200G"), (702, "Smoked Almonds")])},
    )
    assert _link(conn) == {"invoices": 1, "lines": 2}
    inv = conn.invoices["CND/26-27/6400"]
    assert inv["so_number"] == "50033210097019"
    assert inv["lines"] == {1: ["Nutworks Cashew 200g", 701], 2: ["Smoked Almonds", 702]}


def test_an_updated_so_gets_its_invoice_lines_back():
    # The SO's lines were deleted and inserted again with new ids: the
    # invoice still names the SO, but its item lost its SO line.
    conn = _Conn(
        invoices={"CND/26-27/5839": {"so_number": "4201124157", "reference": "4201124157",
                                     "lines": {1: ["Healthy Choice Chia Seeds 100 g", None]}}},
        sos={"4201124157": (9, [(905, "Healthy Choice Chia Seeds 100 g")])},
    )
    assert _link(conn) == {"invoices": 1, "lines": 1}
    assert conn.invoices["CND/26-27/5839"]["lines"][1][1] == 905


def test_existing_links_are_never_changed():
    conn = _Conn(
        invoices={"CND/1": {"so_number": "CF-SO/26-27/1459", "reference": "CF-SO/26-27/1459",
                            "lines": {1: ["Smoked Almonds", 102]}}},
        sos={"CF-SO/26-27/1459": (1, [(102, "Smoked Almonds"), (103, "Smoked Almonds")])},
    )
    assert _link(conn) == {"invoices": 0, "lines": 0}
    assert conn.writes == []
    assert conn.invoices["CND/1"]["lines"][1][1] == 102


def test_an_item_that_matches_no_line_of_its_so_stays_untied():
    conn = _Conn(
        invoices={"CND/2": {"so_number": None, "reference": "PO/00884",
                            "lines": {1: ["Assorted Dry Fruit Panchmewa 500g", None]}}},
        sos={"PO/00884": (4, [(401, "King Solomon Medjoul super jumbo 750 g")])},
    )
    assert _link(conn) == {"invoices": 1, "lines": 0}
    assert conn.invoices["CND/2"]["so_number"] == "PO/00884"
    assert conn.invoices["CND/2"]["lines"][1][1] is None


def test_a_service_invoice_with_no_items_still_links_to_its_so():
    conn = _Conn(invoices={"SR/CF/26-27/1": {"so_number": None, "reference": "PO/00852", "lines": {}}},
                 sos={"PO/00852": (2, [(201, "Dried Blueberry 200g")])})
    assert _link(conn) == {"invoices": 1, "lines": 0}
    assert conn.invoices["SR/CF/26-27/1"]["so_number"] == "PO/00852"


def test_references_that_are_still_not_sos_are_left_alone():
    conn = _Conn(invoices={"CND/3": {"so_number": None, "reference": "Challan No. 1172",
                                     "lines": {1: ["Labour", None]}},
                           "CND/4": {"so_number": None, "reference": None, "lines": {1: ["Scrap", None]}}},
                 sos={"PO/00852": (2, [(201, "Dried Blueberry 200g")])})
    assert _link(conn) == {"invoices": 0, "lines": 0}
    assert conn.writes == []


def test_before_the_invoice_tables_exist_nothing_happens():
    conn = _Conn(invoices={}, sos={}, tables=False)
    assert _link(conn) == {"invoices": 0, "lines": 0}


def test_a_failed_link_never_fails_the_so_change(monkeypatch):
    async def _boom(pool):
        raise RuntimeError("database went away")
    monkeypatch.setattr(so_router, "link_saved_invoices", _boom)
    assert asyncio.run(so_router._link_saved_invoices(object())) == 0


def test_the_so_routes_report_how_many_invoices_they_linked(monkeypatch):
    async def _linked(pool):
        return {"invoices": 3, "lines": 5}
    monkeypatch.setattr(so_router, "link_saved_invoices", _linked)
    result = {"summary": {"total_sos": 1}}
    asyncio.run(so_router._link_after_upload(object(), result))
    assert result["summary"]["invoices_linked"] == 3
