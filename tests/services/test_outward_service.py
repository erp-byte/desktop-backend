"""outward_service against a scripted fake connection: what a scan reads from
sfg_box, what is refused, what is written. The SQL runs for real only on a DB."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import asyncpg
import pytest

from app.modules.outward.services import outward_service as svc

AT = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
BOX = "76969502-1"


class User:
    full_name, phone, user_id = "Gate Gita", "9000000000", 7


def _outward(**over):
    row = {"outward_id": 41000001, "invoice_number": "INV-101", "transporter_name": "Fast Lines",
           "vehicle_number": "MH04AB1234", "driver_name": None, "driver_phone": None,
           "lr_number": None, "empty_carton_weight": Decimal("0.500"), "created_by": "Gate Gita",
           "created_at": AT}
    row.update(over)
    return row


def _sfg(**over):
    row = {"carton_id": BOX, "item_type": "fg", "sfg_code": "FG0042", "fg_sku_name": "Almond 500g",
           "job_card_id": 75009889, "job_card_number": "PLAN-9-L1-S3", "entity": "CFPL",
           "floor": "Mezzanine", "stage_bucket": "Packing", "batch_code": "B2112",
           "net_weight": Decimal("10.000"), "gross_weight": Decimal("10.600"), "units": 20,
           "status": "PRINTED"}
    row.update(over)
    return row


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, *, outward="auto", sfg="auto", saved_on=None, insert_error=None,
                 delete="DELETE 1", dc=None, dc_error=None):
        self.outward = _outward() if outward == "auto" else outward
        self.sfg = _sfg() if sfg == "auto" else sfg
        self.saved_on, self.insert_error, self.delete = saved_on, insert_error, delete
        # The challan columns (migration 161); dc_error is what a database without them raises.
        self.dc = dc or {"customer_name": None, "customer_address": None, "from_site": None}
        self.dc_error = dc_error
        self.inserts: list[tuple] = []
        self.updates: list[tuple] = []
        self.calls: list[str] = []

    def is_in_transaction(self):
        return True

    def transaction(self):
        return _Tx()

    async def fetchrow(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append(s)
        if s.startswith("SELECT outward_id, invoice_number") and "FROM outward WHERE outward_id" in s:
            return self.outward
        if s.startswith("SELECT b.outward_id, o.invoice_number"):
            return self.saved_on
        if s.startswith("SELECT carton_id, item_type, sfg_code"):
            return self.sfg
        if s.startswith("INSERT INTO outward_box"):
            if self.insert_error:
                raise self.insert_error
            self.inserts.append(args)
            cols = [c.strip() for c in svc.BOX_COLS.split(",")]
            row = dict(zip(
                ["outward_id", "carton_id", "item_type", "article", "sfg_code", "job_card_id",
                 "job_card_number", "batch_code", "units", "label_net_weight", "label_gross_weight",
                 "empty_carton_weight", "gross_weight", "net_weight", "scanned_by"], args))
            row["scanned_at"] = AT
            return {c: row[c] for c in cols}
        if s.startswith("INSERT INTO outward ("):
            if self.insert_error:
                raise self.insert_error
            self.inserts.append(args)
            return _outward(outward_id=args[0], invoice_number=args[1], transporter_name=args[2],
                            vehicle_number=args[3], empty_carton_weight=args[7], created_by=args[8])
        if s.startswith("SELECT outward_id FROM outward WHERE UPPER"):
            return {"outward_id": 41000001}
        if s.startswith("SELECT COUNT(*) AS boxes"):
            return {"boxes": len(self.inserts), "gross_weight": Decimal("12.345"),
                    "net_weight": Decimal("11.845")}
        if s.startswith("SELECT customer_name, customer_address, from_site FROM outward"):
            if self.dc_error:
                raise self.dc_error
            return self.dc if self.outward else None
        if s.startswith("UPDATE outward SET customer_name"):
            if self.dc_error:
                raise self.dc_error
            if self.outward is None:
                return None
            self.updates.append(args)
            return {"customer_name": args[1], "customer_address": args[2], "from_site": args[3]}
        raise AssertionError(f"unexpected fetchrow: {s[:90]}")

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append(s)
        if s.startswith("SELECT outward_id, carton_id") and "FROM outward_box" in s:
            return []
        raise AssertionError(f"unexpected fetch: {s[:90]}")

    async def execute(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append(s)
        if s.startswith("DELETE FROM outward_box"):
            return self.delete
        raise AssertionError(f"unexpected execute: {s[:90]}")


def run(coro):
    return asyncio.run(coro)


def refused(coro) -> svc.OutwardError:
    with pytest.raises(svc.OutwardError) as caught:
        run(coro)
    return caught.value


# ── The sum ─────────────────────────────────────────────────────────────────

def test_net_is_gross_less_the_empty_carton():
    assert svc.net_weight(Decimal("12.345"), Decimal("0.500")) == Decimal("11.845")


@pytest.mark.parametrize("gross", ["0.500", "0.400"])
def test_a_box_no_heavier_than_its_empty_carton_is_refused(gross):
    with pytest.raises(svc.OutwardError) as caught:
        svc.net_weight(Decimal(gross), Decimal("0.500"))
    assert caught.value.error == "gross_not_above_empty"


def test_weights_are_read_from_text_and_rounded_to_the_gram():
    assert svc.read_weight(" 12.3456 ", "Gross weight", zero_ok=False) == Decimal("12.346")
    assert svc.read_weight(0, "Empty carton weight", zero_ok=True) == Decimal("0.000")


@pytest.mark.parametrize("value", ["abc", "", "-1", "nan", "inf", 0])
def test_a_bad_gross_weight_is_refused(value):
    with pytest.raises(svc.OutwardError) as caught:
        svc.read_weight(value, "Gross weight", zero_ok=False)
    assert caught.value.error == "invalid_weight"


def test_the_box_id_is_read_from_either_sticker():
    assert svc.box_code(f"  {BOX} ") == BOX
    assert svc.box_code('{"tx": "TR-1", "bi": "BX-9"}') == "BX-9"
    with pytest.raises(svc.OutwardError):
        svc.box_code("   ")


# ── Opening an outward ──────────────────────────────────────────────────────

def test_an_outward_is_opened_with_its_details():
    conn = FakeConn()
    out = run(svc.create_outward(conn, User(), invoice_number=" INV-101 ", vehicle_number="MH04AB1234",
                                 empty_carton_weight="0.5", transporter_name="Fast Lines"))
    args = conn.inserts[0]
    assert args[1] == "INV-101" and args[3] == "MH04AB1234"
    assert args[7] == Decimal("0.500") and args[8] == "Gate Gita" and args[9] == 7
    assert out["empty_carton_weight"] == 0.5 and out["totals"]["boxes"] == 0


def test_an_outward_needs_an_invoice_and_a_vehicle():
    assert refused(svc.create_outward(FakeConn(), User(), invoice_number="  ", vehicle_number="X",
                                      empty_carton_weight=1)).error == "invoice_required"
    assert refused(svc.create_outward(FakeConn(), User(), invoice_number="INV-1", vehicle_number=" ",
                                      empty_carton_weight=1)).error == "vehicle_required"


def test_an_invoice_has_one_outward():
    class Taken(asyncpg.UniqueViolationError):
        constraint_name = svc.INVOICE_INDEX

    err = refused(svc.create_outward(FakeConn(insert_error=Taken("dup")), User(),
                                     invoice_number="INV-101", vehicle_number="X",
                                     empty_carton_weight=1))
    assert err.status == 409 and err.error == "invoice_exists"
    assert err.details["outward_id"] == 41000001


# ── Scanning a box ──────────────────────────────────────────────────────────

def test_a_scan_shows_the_box_as_sfg_box_has_it():
    out = run(svc.lookup_box(FakeConn(), 41000001, BOX))
    assert out["box"]["article"] == "Almond 500g" and out["box"]["item_type"] == "fg"
    assert out["box"]["label_net_weight"] == 10.0 and out["empty_carton_weight"] == 0.5


def test_a_box_with_no_printed_name_is_shown_by_its_code():
    out = run(svc.lookup_box(FakeConn(sfg=_sfg(fg_sku_name=None, item_type="sfg")), 41000001, BOX))
    assert out["box"]["article"] == "FG0042"


def test_a_box_sfg_box_does_not_hold_is_refused():
    err = refused(svc.lookup_box(FakeConn(sfg=None), 41000001, BOX))
    assert err.status == 404 and err.error == "box_not_found"


def test_a_box_already_out_is_refused_with_its_invoice():
    conn = FakeConn(saved_on={"outward_id": 41000099, "invoice_number": "INV-077"})
    err = refused(svc.lookup_box(conn, 41000001, BOX))
    assert err.error == "duplicate_box" and "INV-077" in err.message
    here = FakeConn(saved_on={"outward_id": 41000001, "invoice_number": "INV-101"})
    assert "this invoice" in refused(svc.save_box(here, User(), 41000001, raw_code=BOX,
                                                  gross_weight=12)).message
    assert here.inserts == []


def test_an_unknown_outward_is_refused():
    err = refused(svc.lookup_box(FakeConn(outward=None), 5, BOX))
    assert err.status == 404 and err.error == "outward_not_found"


def test_a_box_is_saved_with_its_details_and_net_weight():
    conn = FakeConn()
    out = run(svc.save_box(conn, User(), 41000001, raw_code=BOX, gross_weight="12.345"))
    args = conn.inserts[0]
    assert args[:9] == (41000001, BOX, "fg", "Almond 500g", "FG0042", 75009889, "PLAN-9-L1-S3",
                        "B2112", 20)
    # label net, label gross, empty carton, gross, net
    assert args[9:14] == (Decimal("10.000"), Decimal("10.600"), Decimal("0.500"),
                          Decimal("12.345"), Decimal("11.845"))
    assert args[14:] == ("Gate Gita", 7)
    assert out["box"]["net_weight"] == 11.845 and out["box"]["gross_weight"] == 12.345
    assert out["totals"]["boxes"] == 1
    # The outward is locked before its empty carton weight is used.
    assert any(c.endswith("FOR UPDATE") for c in conn.calls)


def test_a_box_lighter_than_the_empty_carton_is_not_saved():
    conn = FakeConn()
    err = refused(svc.save_box(conn, User(), 41000001, raw_code=BOX, gross_weight="0.5"))
    assert err.error == "gross_not_above_empty" and conn.inserts == []


def test_a_box_saved_by_someone_else_meanwhile_is_a_duplicate():
    conn = FakeConn(insert_error=asyncpg.UniqueViolationError("dup"))
    err = refused(svc.save_box(conn, User(), 41000001, raw_code=BOX, gross_weight=12))
    assert err.status == 409 and err.error == "duplicate_box"


def test_a_box_is_taken_off_and_one_not_there_is_refused():
    assert run(svc.remove_box(FakeConn(), 41000001, BOX))["removed"] == BOX
    err = refused(svc.remove_box(FakeConn(delete="DELETE 0"), 41000001, BOX))
    assert err.status == 404 and err.error == "box_not_on_outward"


# ── The delivery challan ────────────────────────────────────────────────────

ACME = {"customer_name": "Acme Retail", "customer_address": "12 Dock Road\nPune 411001",
        "from_site": "W202"}


def test_an_outward_reads_with_what_its_challan_prints():
    out = run(svc.get_outward(FakeConn(dc=ACME), 41000001))
    assert {k: out[k] for k in ACME} == ACME and out["dc_ready"] is True
    assert out["invoice_number"] == "INV-101" and out["boxes"] == []


def test_an_outward_still_reads_on_a_database_without_migration_161():
    out = run(svc.get_outward(FakeConn(dc_error=asyncpg.UndefinedColumnError("no column")), 41000001))
    assert out["dc_ready"] is False
    assert (out["customer_name"], out["customer_address"], out["from_site"]) == (None, None, None)
    assert out["invoice_number"] == "INV-101" and out["totals"]["boxes"] == 0


def test_the_challan_details_are_saved_trimmed_and_the_site_by_its_canonical_name():
    conn = FakeConn()
    out = run(svc.save_dc_details(conn, 41000001, customer_name="  Acme Retail ",
                                  customer_address=" 12 Dock Road\nPune 411001 \n",
                                  from_site="Warehouse W202"))
    assert conn.updates == [(41000001, "Acme Retail", "12 Dock Road\nPune 411001", "W202")]
    assert out == {"outward_id": 41000001, **ACME, "dc_ready": True}


@pytest.mark.parametrize("over, error", [
    ({"customer_name": "   "}, "customer_required"),
    ({"customer_name": "x" * 201}, "customer_too_long"),
    ({"customer_address": None}, "address_required"),
    ({"customer_address": "x" * 1001}, "address_too_long"),
    ({"from_site": ""}, "from_site_invalid"),
    ({"from_site": "Customer godown"}, "from_site_invalid"),   # not one of our sites
    ({"from_site": "Cold Storage"}, "from_site_invalid"),      # a label, not a store
])
def test_challan_details_that_cannot_be_printed_are_refused(over, error):
    conn = FakeConn()
    err = refused(svc.save_dc_details(conn, 41000001, **{**ACME, **over}))
    assert err.status == 422 and err.error == error and conn.updates == []


def test_challan_details_for_an_unknown_outward_are_refused():
    err = refused(svc.save_dc_details(FakeConn(outward=None), 5, **ACME))
    assert err.status == 404 and err.error == "outward_not_found"
