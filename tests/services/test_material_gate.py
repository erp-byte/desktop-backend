"""A job card is not created while its material is short in Stock Take.

material_check.shortage_refusal is what the job card routes ask. These pin the
rules it applies:

  * needed is the indent the job card will carry (qty x multiplier / (1 - loss));
  * RM short blocks; PM does not until settings.MATERIAL_GATE_TYPES names it;
  * what Stores has ISSUED on a request raised for a line covers that line's own
    need (it has left Stock Take and is on the floor for that line) and never
    another line's;
  * a database with no Stock Take tables blocks nothing.
"""
import pytest

from app.modules.production.services import job_card_v2, material_check
from app.modules.stock_take.services import latest_stock_service

pytestmark = pytest.mark.material_gate


def _line(plan_line_id, bom_id, kg, fg=None):
    return {"plan_line_id": plan_line_id, "plan_id": 500, "fg_sku_name": fg or f"FG {plan_line_id}",
            "bom_id": bom_id, "planned_qty_kg": kg, "planned_qty_units": None, "plan_status": "draft"}


def _bom(bom_id, material, qpu, *, kind="rm", uom="kg", loss=0):
    return {"bom_id": bom_id, "material_sku_name": material, "item_type": kind, "uom": uom,
            "quantity_per_unit": qpu, "loss_pct": loss}


def _req(plan_line_id, material, issued, status="issued", rid=1):
    from datetime import datetime, timezone
    return {"requisition_id": rid, "plan_line_id": plan_line_id, "job_card_id": None,
            "material_sku_name": material, "status": status, "requested_qty": issued,
            "requested_unit": "kg", "issued_qty": issued if status in ("issued", "received") else None,
            "raised_by": "Planner", "raised_at": datetime(2026, 12, 21, tzinfo=timezone.utc)}


class FakeConn:
    def __init__(self, lines, bom, requests=()):
        self.lines, self.bom, self.requests = lines, bom, list(requests)

    def transaction(self):
        class _Tx:
            async def __aenter__(self): return None
            async def __aexit__(self, *exc): return False
        return _Tx()

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())
        if "FROM production_plan_line_v2" in s:
            wanted = set(args[0])
            return [l for l in self.lines if l["plan_line_id"] in wanted or l["plan_id"] in wanted]
        if "FROM floor_requisition" in s:
            return [r for r in self.requests if r["plan_line_id"] in set(args[0])]
        if s.startswith("SELECT DISTINCT l.material_sku_name"):
            return [{"material_sku_name": b["material_sku_name"]} for b in self.bom]
        if "FROM bom_line" in s:
            return [b for b in self.bom if b["bom_id"] in set(args[0])]
        raise AssertionError(s[:90])


@pytest.fixture(autouse=True)
def world(monkeypatch):
    """kg-basis multiplier (1 kg of FG = 1 unit), RM gated, and a stock to fill."""
    stock: list[dict] = []

    async def multiplier(conn, *, fg_sku_name, qty_kg, qty_units=None):
        return (float(qty_kg or 0), "kg", None)

    async def totals(conn):
        return stock

    monkeypatch.setattr(job_card_v2, "resolve_bom_multiplier", multiplier)
    monkeypatch.setattr(latest_stock_service, "fetch_item_totals", totals)
    monkeypatch.setattr(material_check, "_gate_setting", lambda: "rm")
    return stock


def _stock(name, kg, qty=0):
    return {"name": name, "type": "RM", "kg": kg, "qty": qty}


@pytest.mark.asyncio
async def test_short_rm_blocks_and_says_by_how_much(world):
    world.append(_stock("CASHEW 320", 60))
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)])
    refusal = await material_check.shortage_refusal(conn, [1])
    assert refusal["error"] == "material_short"
    assert refusal["shortages"] == [{"material": "Cashew 320", "item_type": "rm", "unit": "kg",
                                     "needed": 100.0, "issued_to_order": 0.0,
                                     "in_stock": 60.0, "short_by": 40.0}]
    assert "Cashew 320: needs 100 kg, 60 kg in stock, short by 40 kg" in refusal["message"]


@pytest.mark.asyncio
async def test_enough_stock_lets_the_job_card_through(world):
    world.append(_stock("cashew 320", 100))           # name matched whatever the case
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)])
    assert await material_check.shortage_refusal(conn, [1]) is None


@pytest.mark.asyncio
async def test_needed_includes_the_loss_the_indent_carries(world):
    world.append(_stock("Cashew 320", 100))
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1, loss=2)])
    refusal = await material_check.shortage_refusal(conn, [1])
    assert refusal["shortages"][0]["needed"] == 102.041      # 100 / 0.98
    assert refusal["shortages"][0]["short_by"] == 2.041


@pytest.mark.asyncio
async def test_the_quantity_being_carded_is_what_is_checked(world):
    world.append(_stock("Cashew 320", 60))
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)])
    assert await material_check.shortage_refusal(conn, [1], {1: (50, None)}) is None
    assert (await material_check.shortage_refusal(conn, [1], {1: (70, None)}))["shortages"][0]["short_by"] == 10.0


@pytest.mark.asyncio
async def test_pm_short_does_not_block_until_it_is_gated(world, monkeypatch):
    world.append(_stock("Cashew 320", 100))
    conn = FakeConn([_line(1, 10, 100)],
                    [_bom(10, "Cashew 320", 1), _bom(10, "PM24-Pouch 250g", 4, kind="pm", uom="pcs")])
    assert await material_check.shortage_refusal(conn, [1]) is None
    check = await material_check.check_lines(conn, [1])
    pm = next(m for m in check["materials"] if m["item_type"] == "pm")
    assert (pm["status"], pm["short_by"], pm["unit"]) == ("no_stock", 400.0, "pcs")
    assert check["blocked"] is False

    monkeypatch.setattr(material_check, "_gate_setting", lambda: "rm,pm")
    refusal = await material_check.shortage_refusal(conn, [1])
    assert [s["material"] for s in refusal["shortages"]] == ["PM24-Pouch 250g"]


@pytest.mark.asyncio
async def test_material_issued_for_the_line_covers_it(world):
    """Stores issued the 100 kg on a request raised for this line: it has left
    Stock Take, and the job card it was issued for must not be blocked by that."""
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)],
                    requests=[_req(1, "Cashew 320", 100)])
    assert await material_check.shortage_refusal(conn, [1]) is None
    m = (await material_check.check_lines(conn, [1]))["materials"][0]
    assert (m["issued_to_order"], m["in_stock"], m["short_by"], m["status"]) == (100.0, 0.0, 0.0, "ok")


@pytest.mark.asyncio
async def test_a_request_only_raised_covers_nothing(world):
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)],
                    requests=[_req(1, "Cashew 320", 100, status="raised")])
    refusal = await material_check.shortage_refusal(conn, [1])
    assert refusal["shortages"][0]["short_by"] == 100.0
    m = (await material_check.check_lines(conn, [1]))["materials"][0]
    assert [r["status"] for r in m["requests"]] == ["raised"]        # shown, so it is not asked for twice


@pytest.mark.asyncio
async def test_issued_to_one_line_never_covers_another(world):
    """150 kg issued for line 1, which needs 100: line 2's 50 kg is still short."""
    conn = FakeConn([_line(1, 10, 100), _line(2, 11, 50)],
                    [_bom(10, "Cashew 320", 1), _bom(11, "Cashew 320", 1)],
                    requests=[_req(1, "Cashew 320", 150)])
    assert await material_check.shortage_refusal(conn, [1]) is None
    refusal = await material_check.shortage_refusal(conn, [2])
    assert refusal["shortages"][0]["short_by"] == 50.0
    both = (await material_check.check_lines(conn, [1, 2]))["materials"][0]
    assert (both["needed"], both["issued_to_order"], both["short_by"]) == (150.0, 100.0, 50.0)


@pytest.mark.asyncio
async def test_no_stock_take_tables_blocks_nothing(monkeypatch):
    async def missing(conn):
        return None
    monkeypatch.setattr(latest_stock_service, "fetch_item_totals", missing)
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)])
    assert await material_check.shortage_refusal(conn, [1]) is None
    assert (await material_check.check_lines(conn, [1]))["stock_available"] is False


@pytest.mark.asyncio
async def test_the_gate_can_be_switched_off(world, monkeypatch):
    monkeypatch.setattr(material_check, "_gate_setting", lambda: "")
    conn = FakeConn([_line(1, 10, 100)], [_bom(10, "Cashew 320", 1)])
    assert await material_check.shortage_refusal(conn, [1]) is None


@pytest.mark.asyncio
async def test_a_blank_unit_is_pieces_for_pm_and_kg_for_rm():
    assert material_check._unit("", "pm") == ("pcs", 1.0)
    assert material_check._unit(None, "rm") == ("kg", 1.0)
    assert material_check._unit("gm", "rm") == ("kg", 0.001)
    assert material_check._unit("Nos", "pm") == ("pcs", 1.0)
