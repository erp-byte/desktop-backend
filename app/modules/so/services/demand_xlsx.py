"""The Demand page's Excel download (GET /api/v1/so/demand/export).

Three sheets from demand.build_demand's answer:

    RM to order   one row per RM, as the page's By material tab, To order kept
                  as a formula (=MAX(0, needed - in stock - on order)) so a
                  corrected figure recalculates, and a SUM total row under it;
                  FG articles left out of the total are named below it
    RM by FG      which FG article needs how much of each RM
    Not costed    the FG articles whose RM could not be worked out, and why
"""
from __future__ import annotations

import io
from datetime import date
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HEADER_ROW = 4
KG_FORMAT = "#,##0.000"

SO_TYPE_LABEL = {"all": "All SOs", "customer": "Customer SOs", "internal": "Internal SOs"}
REASON = {"no_kg": "No kg on the SO lines", "no_bom": "No BOM found", "no_rm_lines": "BOM has no RM lines"}

_RM_COLUMNS = [("RM", 40), ("Needed kg", 14), ("In stock kg", 14), ("On order kg", 14), ("To order kg", 14),
               ("Matched in Stock Take", 50), ("Open POs", 50), ("Needed for", 60)]
_BY_FG_COLUMNS = [("RM", 40), ("FG article", 44), ("Co.", 8), ("Need kg", 14), ("Sold as RM", 12)]
_NOT_COSTED_COLUMNS = [("FG article", 44), ("Co.", 8), ("Pending kg", 14), ("To make kg", 14),
                       ("Reason", 24), ("Detail", 50), ("SO no.", 40)]

_HEAD_FILL = PatternFill("solid", fgColor="FFFF00")
_THIN = Side(style="thin", color="999999")
_BOX = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _kg(v) -> str:
    """kg inside a text cell: up to 3 decimals, no trailing zeros."""
    return f"{float(v or 0):,.3f}".rstrip("0").rstrip(".")


def _score(s) -> str:
    return "exact" if float(s) >= 1 else f"{float(s):.2f}"


def file_name(as_of: date, company: str, so_type: str) -> str:
    parts = ["RM to order"]
    if company:
        parts.append(company)
    if so_type != "all":
        parts.append(SO_TYPE_LABEL.get(so_type, so_type))
    parts.append(f"{as_of:%d.%m.%Y}")
    return " ".join(parts) + ".xlsx"


def _header(ws, row: int, columns: list[tuple[str, int]]) -> None:
    for c, (name, width) in enumerate(columns, start=1):
        cell = ws.cell(row, c, name)
        cell.font = Font(bold=True)
        cell.fill = _HEAD_FILL
        cell.border = _BOX
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        ws.column_dimensions[get_column_letter(c)].width = width


def _rm_sheet(ws, out: dict[str, Any], *, as_of: date, company: str, so_type: str) -> None:
    materials = out.get("materials") or []
    s = out.get("summary") or {}
    ws.cell(1, 1, " · ".join(["RM to order for pending SOs", f"as of {as_of:%d-%m-%Y}",
                              company or "All companies", SO_TYPE_LABEL.get(so_type, so_type)])).font = Font(bold=True, size=12)
    ws.cell(2, 1, "To order = Needed − In stock − On order, never below 0. In stock = Stock Take Fresh Stock, "
                  "every warehouse and floor. On order = open POs less the boxes already received. Names are "
                  f"matched by cosine similarity (score {float(out.get('threshold') or 0):.2f} or more). "
                  "Packing material is left out.")
    if out.get("notes"):
        ws.cell(3, 1, "  ".join(out["notes"])).font = Font(color="9C5700")
    _header(ws, HEADER_ROW, _RM_COLUMNS)

    first = HEADER_ROW + 1
    if not materials:
        ws.cell(first, 1, "No RM needed for the pending SOs with these filters.")
    for r, m in enumerate(materials, start=first):
        ws.cell(r, 1, m["name"])
        for c, key in ((2, "needed_kg"), (3, "in_stock_kg"), (4, "on_order_kg")):
            ws.cell(r, c, m[key]).number_format = KG_FORMAT
        to_order = ws.cell(r, 5, f"=MAX(0,B{r}-C{r}-D{r})")
        to_order.number_format = KG_FORMAT
        to_order.font = Font(bold=True)
        ws.cell(r, 6, "; ".join(f"{x['name']} ({_kg(x['kg'])} kg, {_score(x['score'])})"
                                for x in m.get("stock") or []) or "Not found")
        ws.cell(r, 7, "; ".join(f"{o.get('po_number') or o.get('transaction_no')} ({_kg(o['open_kg'])} kg"
                                + (f", {o['vendor']})" if o.get("vendor") else ")")
                                for o in m.get("orders") or []) or None)
        ws.cell(r, 8, "; ".join(f"{f['name']} [{f['company']}] ({_kg(f['need_kg'])} kg)"
                                for f in m.get("fgs") or []))
    last = first + len(materials) - 1

    total = (last if materials else first) + 1
    to_order_count = sum(1 for m in materials if m["to_order_kg"] > 0)
    ws.cell(total, 1, f"Total ({len(materials)} RM, {to_order_count} to order)")
    for c in range(2, 6):
        col = get_column_letter(c)
        ws.cell(total, c, f"=SUM({col}{first}:{col}{last})" if materials else 0).number_format = KG_FORMAT
    for c in range(1, 6):
        ws.cell(total, c).font = Font(bold=True)
        ws.cell(total, c).border = Border(top=Side(style="medium"))

    n = int(s.get("not_costed") or 0)
    if n:
        ws.cell(total + 1, 1,
                f"Not counted above: {n} FG article{'s' if n != 1 else ''} ({_kg(s.get('not_costed_kg'))} kg to make) "
                "with no BOM, no RM lines on the BOM or no kg on the SO. See the Not costed sheet.").font = Font(
            italic=True, color="9C0006")

    ws.freeze_panes = f"B{first}"
    if materials:
        ws.auto_filter.ref = f"A{HEADER_ROW}:{get_column_letter(len(_RM_COLUMNS))}{last}"


def _by_fg_sheet(ws, out: dict[str, Any]) -> None:
    _header(ws, 1, _BY_FG_COLUMNS)
    r = 2
    for m in out.get("materials") or []:
        for f in m.get("fgs") or []:
            ws.cell(r, 1, m["name"])
            ws.cell(r, 2, f["name"])
            ws.cell(r, 3, f["company"])
            ws.cell(r, 4, f["need_kg"]).number_format = KG_FORMAT
            ws.cell(r, 5, "Yes" if f.get("direct") else "No")
            r += 1
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_BY_FG_COLUMNS))}{max(1, r - 1)}"


def _not_costed_sheet(ws, out: dict[str, Any]) -> None:
    _header(ws, 1, _NOT_COSTED_COLUMNS)
    r = 2
    for f in out.get("fgs") or []:
        if f["status"] not in REASON:
            continue
        ws.cell(r, 1, f["name"])
        ws.cell(r, 2, f["company"])
        ws.cell(r, 3, f["pending_kg"]).number_format = KG_FORMAT
        ws.cell(r, 4, f["to_make_kg"]).number_format = KG_FORMAT
        ws.cell(r, 5, REASON[f["status"]])
        ws.cell(r, 6, "; ".join(f.get("issues") or []) or None)
        ws.cell(r, 7, ", ".join(dict.fromkeys(l["so_no"] for l in f.get("so_lines") or [] if l.get("so_no"))) or None)
        r += 1
    if r == 2:
        ws.cell(2, 1, "Every pending FG article could be costed.")
    ws.freeze_panes = "A2"


def demand_xlsx(out: dict[str, Any], *, as_of: date, company: str, so_type: str) -> bytes:
    """The workbook for one demand answer (demand.build_demand / fetch_demand)."""
    wb = Workbook()
    _rm_sheet(wb.active, out, as_of=as_of, company=company, so_type=so_type)
    wb.active.title = "RM to order"
    _by_fg_sheet(wb.create_sheet("RM by FG"), out)
    _not_costed_sheet(wb.create_sheet("Not costed"), out)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
