"""The Demand page's Excel download: RM to order (with a total), RM by FG, and
the FG articles left out of the total."""
from __future__ import annotations

import io
from datetime import date

from openpyxl import load_workbook

from app.modules.so.services import demand_xlsx as DX
from tests.services.test_demand_calc import CASHEW_BOM, bom, build, po, row, stock

AS_OF = date(2026, 12, 8)


def sample():
    mix = bom(2, "Mix 1kg", [("Almond 27/30", "rm", 0.2, 0), ("Cashew W320", "rm", 0.8, 0)])
    return build([row(1, "Cashew Roasted Salted 200g", 100, so="CF-SO/26-27/7"), row(2, "Mix 1kg", 50),
                  row(3, "Mystery Snack", 20, so="CF-SO/26-27/9")],
                 boms=[CASHEW_BOM, mix],
                 stock_items=[stock("CASHEW W 320", 30), stock("Almond 27/30", 50)],
                 pos=[po("Cashew W320", 50)])


def workbook(out, *, company=""):
    return load_workbook(io.BytesIO(DX.demand_xlsx(out, as_of=AS_OF, company=company)))


def values(ws, r, cols=8):
    return [ws.cell(r, c).value for c in range(1, cols + 1)]


def test_the_sheets():
    assert workbook(sample()).sheetnames == ["RM to order", "RM by FG", "Not costed"]


def test_rm_rows_follow_the_page_with_a_live_to_order_formula():
    ws = workbook(sample())["RM to order"]
    h = DX.HEADER_ROW
    assert values(ws, h) == ["RM", "Needed kg", "In stock kg", "On order kg", "To order kg",
                             "Matched in Stock Take", "Open POs", "Needed for"]
    # Cashew: 100 + 40 needed, 30 in stock, 50 on order -> 60 to order; Almond: 10 needed, 50 in stock.
    first, second = values(ws, h + 1), values(ws, h + 2)
    assert first[:5] == ["Cashew W320", 140, 30, 50, f"=MAX(0,B{h + 1}-C{h + 1}-D{h + 1})"]
    assert first[5] == "CASHEW W 320 (30 kg, exact)"
    assert first[6] == "CF/PO/2026-27/00100 (50 kg, Nut Traders)"
    assert first[7] == "Cashew Roasted Salted 200g [CFPL] (100 kg); Mix 1kg [CFPL] (40 kg)"
    assert second[:4] == ["Almond 27/30", 10, 50, 0]


def test_the_total_row_sums_the_columns():
    ws = workbook(sample())["RM to order"]
    t = DX.HEADER_ROW + 3
    a, b = DX.HEADER_ROW + 1, DX.HEADER_ROW + 2
    assert values(ws, t, 5) == ["Total (2 RM, 1 to order)", f"=SUM(B{a}:B{b})", f"=SUM(C{a}:C{b})",
                                f"=SUM(D{a}:D{b})", f"=SUM(E{a}:E{b})"]


def test_fgs_left_out_of_the_total_are_named_under_it():
    ws = workbook(sample())["RM to order"]
    note = ws.cell(DX.HEADER_ROW + 4, 1).value
    assert note.startswith("Not counted above: 1 FG article (20 kg to make)")
    assert "Not costed sheet" in note


def test_the_title_names_the_date_and_company():
    ws = workbook(sample(), company="CDPL")["RM to order"]
    assert ws.cell(1, 1).value == "RM to order for pending customer SOs · as of 08-12-2026 · CDPL"
    assert workbook(sample())["RM to order"].cell(1, 1).value == \
        "RM to order for pending customer SOs · as of 08-12-2026 · All companies"
    assert "To order = Needed − In stock − On order" in ws.cell(2, 1).value


def test_notes_from_the_calculation_are_kept():
    out = sample()
    out["notes"] = ["The SFG map is not on this database."]
    assert workbook(out)["RM to order"].cell(3, 1).value == "The SFG map is not on this database."


def test_rm_by_fg_has_one_row_per_rm_and_fg():
    ws = workbook(sample())["RM by FG"]
    assert values(ws, 1, 5) == ["RM", "FG article", "Co.", "Need kg", "Sold as RM"]
    assert [values(ws, r, 5) for r in (2, 3, 4)] == [
        ["Cashew W320", "Cashew Roasted Salted 200g", "CFPL", 100, "No"],
        ["Cashew W320", "Mix 1kg", "CFPL", 40, "No"],
        ["Almond 27/30", "Mix 1kg", "CFPL", 10, "No"],
    ]


def test_not_costed_lists_the_reason():
    ws = workbook(sample())["Not costed"]
    assert values(ws, 1, 7) == ["FG article", "Co.", "Pending kg", "To make kg", "Reason", "Detail", "SO no."]
    assert values(ws, 2, 7) == ["Mystery Snack", "CFPL", 20, 20, "No BOM found", None, "CF-SO/26-27/9"]


def test_nothing_pending_still_gives_a_workbook_with_zero_totals():
    ws = workbook(build([]))["RM to order"]
    assert ws.cell(DX.HEADER_ROW + 1, 1).value == "No RM needed for the pending SOs with these filters."
    assert values(ws, DX.HEADER_ROW + 2, 5) == ["Total (0 RM, 0 to order)", 0, 0, 0, 0]


def test_file_name():
    assert DX.file_name(AS_OF, "") == "RM to order 08.12.2026.xlsx"
    assert DX.file_name(AS_OF, "CFPL") == "RM to order CFPL 08.12.2026.xlsx"
