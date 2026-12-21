"""RM + PM a set of process order lines needs, against Stock Take.

Two uses of one calculation:

  * check_plan_materials — POST /plans-v2/material-check: the table shown after a
    process order is created, BEFORE its job cards are.
  * shortage_refusal — the block: a job card is not created while a material it
    needs is short. Called by the routes that create job cards.

WHAT "NEEDED" MEANS
    Exactly what job_card_v2._materialise_indents writes when the cards are made,
    so this and the indents cannot disagree:

        multiplier = resolve_bom_multiplier(fg, kg, units)
        needed     = quantity_per_unit x multiplier / (1 - loss% / 100)

    over the line's BOM lines typed rm or pm with a quantity above 0. A BOM line
    of any other type (sfg) is not indented and is left out here too. The
    per-plan BOM override tables are not read, because the indents do not read
    them either.

WHAT "IN STOCK" MEANS
    Stock Take's Fresh Stock per article over every warehouse and floor
    (latest_stock_service.fetch_item_totals — the figure its stock page shows).
    Stock Take is reduced when Stores ISSUES a floor requisition
    (floor_requisition/services/requisition_service._reduce_stock_on_issue), so
    material sent for consumption is already out of this figure.

    Stock Take names are typed by hand, so a stock article is matched to a BOM
    material by name (so/services/name_match, the SO Demand page's matcher):
    every stock article goes to the ONE material name it scores highest against,
    out of every material on an active BOM — not only these lines' — so a stock
    article that belongs to some other material is not pulled in just because
    nothing closer was asked for. The articles counted are returned, so the match
    can be read rather than trusted.

WHAT "ISSUED TO THIS ORDER" MEANS
    Material Stores has already issued on a requisition raised for one of these
    lines (floor_requisition.plan_line_id, status issued or received). It has
    left Stock Take — it is on the floor, for this line — so it counts as covered
    for THAT line, up to what the line needs. Without it, issuing material for a
    process order would take it out of stock and then block the very job card it
    was issued for.

        short = max(0, needed - issued to these lines - in stock)

UNITS
    A material whose BOM unit is a weight (kg, g) is compared in kg. Any other
    unit (pcs, nos, ...) is compared against Stock Take's counted quantity.
"""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from typing import Any, Iterable, Optional

from app.modules.so.services.name_match import NameIndex, normalise

_GRAMS = frozenset({"g", "gm", "gms", "gram", "grams", "gr", "grm"})
_KGS = frozenset({"kg", "kgs", "kilogram", "kilograms", ""})

#: "Not short" tolerance, so 12.3449999 needed against 12.345 in stock is covered.
_EPS = 0.0005


def _r3(v: float) -> float:
    return round(float(v or 0), 3)


def _unit(uom, kind: str = "rm") -> tuple[str, float]:
    """('kg' | 'pcs', factor to that unit) for a BOM line's unit.

    The floor requisition's own rule (floor_requisition/rules.unit_for), so the
    check and a request raised from it carry the same unit: a recognised weight
    is kg, a recognised count is pieces, and anything else — blank included — is
    pieces for PM and kg for RM. Grams are a weight (x 0.001)."""
    from app.modules.floor_requisition import rules
    u = str(uom or "").strip().lower()
    if u in _GRAMS:
        return "kg", 0.001
    return rules.unit_for(u, kind), 1.0


@lru_cache(maxsize=1)
def _gate_setting() -> str:
    """settings.MATERIAL_GATE_TYPES, read once. "rm" when the settings cannot be
    built (a test process with no DATABASE_URL), which is also the default."""
    try:
        from app.config import Settings
        return str(Settings().MATERIAL_GATE_TYPES or "")  # pyright: ignore[reportCallIssue]
    except Exception:  # noqa: BLE001
        return "rm"


def gate_types() -> frozenset[str]:
    """Material types whose shortage blocks a job card (settings.MATERIAL_GATE_TYPES)."""
    return frozenset(t for t in (p.strip().lower() for p in _gate_setting().split(","))
                     if t in ("rm", "pm"))


async def _compute(conn, lines: list, qty_by_line: Optional[dict[int, tuple]] = None) -> dict[str, Any]:
    """The check for these plan line rows. qty_by_line: {plan_line_id: (kg, units)}
    to use instead of the line's planned quantity (the quantity being carded)."""
    from app.modules.production.services.job_card_v2 import resolve_bom_multiplier
    from app.modules.stock_take.services import latest_stock_service

    qty_by_line = qty_by_line or {}
    bom_ids = sorted({r["bom_id"] for r in lines if r["bom_id"]})
    bom_lines: dict[int, list] = defaultdict(list)
    if bom_ids:
        for b in await conn.fetch(
            "SELECT bom_id, material_sku_name, item_type, uom, quantity_per_unit, loss_pct"
            "  FROM bom_line WHERE bom_id = ANY($1::int[]) ORDER BY bom_id, line_number",
            bom_ids,
        ):
            bom_lines[b["bom_id"]].append(b)

    notes: list[str] = []
    out_lines: list[dict] = []
    need: dict[tuple[str, str, str], dict] = {}     # (norm name, rm|pm, kg|pcs) -> material

    for r in lines:
        kg, units = qty_by_line.get(r["plan_line_id"], (r["planned_qty_kg"], r["planned_qty_units"]))
        info = {"plan_id": r["plan_id"], "plan_line_id": r["plan_line_id"],
                "fg_sku_name": r["fg_sku_name"], "bom_id": r["bom_id"],
                "planned_qty_kg": _r3(kg) if kg is not None else None,
                "planned_qty_units": _r3(units) if units is not None else None,
                "problem": None, "material_count": 0}
        out_lines.append(info)
        if r["plan_status"] == "cancelled":
            info["problem"] = "Plan is cancelled"
            continue
        if not r["bom_id"]:
            info["problem"] = "No BOM on this line"
            continue
        multiplier, basis, _ = await resolve_bom_multiplier(
            conn, fg_sku_name=r["fg_sku_name"], qty_kg=kg, qty_units=units)
        info["basis"] = basis
        if multiplier <= 0:
            info["problem"] = "No planned quantity"
            continue
        for b in bom_lines.get(r["bom_id"], []):
            kind = str(b["item_type"] or "").strip().lower()
            if kind not in ("rm", "pm"):
                continue
            qpu = float(b["quantity_per_unit"] or 0)
            if qpu <= 0:
                continue
            loss = float(b["loss_pct"] or 0)
            net = qpu * multiplier
            gross = net / (1 - loss / 100.0) if loss < 100 else net
            unit, factor = _unit(b["uom"], kind)
            name = str(b["material_sku_name"] or "").strip()
            key = (normalise(name), kind, unit)
            m = need.get(key)
            if m is None:
                m = need[key] = {"material": name, "item_type": kind, "unit": unit,
                                 "needed": 0.0, "needed_before_loss": 0.0,
                                 "by_line": defaultdict(float), "fg_of": {}}
            m["needed"] += gross * factor
            m["needed_before_loss"] += net * factor
            m["by_line"][r["plan_line_id"]] += gross * factor
            m["fg_of"][r["plan_line_id"]] = (r["plan_id"], r["fg_sku_name"])
            info["material_count"] += 1
        if not info["material_count"]:
            info["problem"] = "BOM has no RM or PM lines with a quantity"

    # ── Requests raised for these lines, and what Stores has issued on them ──
    line_ids = [r["plan_line_id"] for r in lines]
    requests: dict[tuple[str, str], list[dict]] = defaultdict(list)      # (norm, unit) -> requests
    issued: dict[tuple[str, str, int], float] = defaultdict(float)       # (norm, unit, line) -> qty
    if line_ids and need:
        try:
            # In a savepoint: a failed statement would otherwise abort the
            # caller's transaction (the job card routes run this inside theirs).
            async with conn.transaction():
                req_rows = await conn.fetch(
                    "SELECT requisition_id, plan_line_id, job_card_id, material_sku_name, status,"
                    "       requested_qty, requested_unit, issued_qty, raised_by, raised_at"
                    "  FROM floor_requisition"
                    " WHERE plan_line_id = ANY($1::bigint[])"
                    " ORDER BY raised_at DESC, requisition_id DESC",
                    line_ids)
        except Exception:  # noqa: BLE001 - migration 154 not applied: no such requests yet
            req_rows = []
            notes.append("Requests raised for a process order are not set up on this database yet.")
        for q in req_rows:
            k = (normalise(q["material_sku_name"]), q["requested_unit"])
            requests[k].append({
                "requisition_id": q["requisition_id"], "plan_line_id": q["plan_line_id"],
                "job_card_id": q["job_card_id"], "status": q["status"],
                "requested_qty": float(q["requested_qty"]) if q["requested_qty"] is not None else None,
                "issued_qty": float(q["issued_qty"]) if q["issued_qty"] is not None else None,
                "unit": q["requested_unit"], "raised_by": q["raised_by"],
                "raised_at": q["raised_at"].isoformat() if q["raised_at"] else None,
            })
            if q["status"] in ("issued", "received") and q["issued_qty"] is not None:
                issued[(k[0], k[1], q["plan_line_id"])] += float(q["issued_qty"])

    # ── Stock Take, each stock article to the one material it matches best ──
    stock = await latest_stock_service.fetch_item_totals(conn)
    stock_available = stock is not None
    if not stock_available:
        notes.append("Stock Take's tables are not on this database, so every stock figure is 0.")
    matched: dict[str, list[dict]] = defaultdict(list)
    if stock and need:
        every = [r["material_sku_name"] for r in await conn.fetch(
            "SELECT DISTINCT l.material_sku_name FROM bom_line l"
            "  JOIN bom_header h ON h.bom_id = l.bom_id"
            " WHERE h.is_active AND lower(l.item_type) IN ('rm', 'pm')")]
        index = NameIndex([m["material"] for m in need.values()] + every)
        wanted = {k[0] for k in need}
        for item in stock:
            kg, qty = float(item.get("kg") or 0), float(item.get("qty") or 0)
            if kg == 0 and qty == 0:
                continue
            hit = index.best(item.get("name"))
            if not hit:
                continue
            target = normalise(hit[0])
            if target in wanted:
                matched[target].append({"name": item.get("name"), "type": item.get("type"),
                                        "kg": _r3(kg), "qty": _r3(qty), "score": round(hit[1], 3)})

    materials: list[dict] = []
    for (norm, kind, unit), m in need.items():
        items = sorted(matched.get(norm, []), key=lambda i: (-i["score"], str(i["name"] or "")))
        stock_kg = sum(i["kg"] for i in items)
        stock_qty = sum(i["qty"] for i in items)
        have = max(0.0, stock_kg if unit == "kg" else stock_qty)
        needed = _r3(m["needed"])
        # Issued to a line covers that line's own need, never another's.
        covered = sum(min(q, issued.get((norm, unit, line), 0.0)) for line, q in m["by_line"].items())
        to_find = max(0.0, m["needed"] - covered)
        short = max(0.0, to_find - have)
        short = 0.0 if short < _EPS else _r3(short)
        if short == 0:
            status = "ok"
        elif have <= 0:
            status = "no_stock"
        else:
            status = "short"
        reqs = requests.get((norm, unit), [])
        materials.append({
            "material": m["material"], "item_type": kind, "unit": unit,
            "needed": needed, "needed_before_loss": _r3(m["needed_before_loss"]),
            "issued_to_order": _r3(covered),
            "in_stock": _r3(have), "stock_kg": _r3(stock_kg), "stock_qty": _r3(stock_qty),
            "short_by": short, "status": status,
            "stock_items": items,
            "used_by": [{"plan_id": m["fg_of"][line][0], "plan_line_id": line,
                         "fg_sku_name": m["fg_of"][line][1], "needed": _r3(q),
                         "issued": _r3(min(q, issued.get((norm, unit, line), 0.0)))}
                        for line, q in m["by_line"].items()],
            "requests": reqs,
        })
    order = {"no_stock": 0, "short": 1, "ok": 2}
    materials.sort(key=lambda x: (order[x["status"]], x["item_type"] != "rm", x["material"].lower()))

    gated = gate_types()
    blocking = [x for x in materials if x["short_by"] > 0 and x["item_type"] in gated]
    return {
        "materials": materials,
        "lines": out_lines,
        "notes": notes,
        "stock_available": stock_available,
        "gate_types": sorted(gated),
        "blocked": bool(blocking) and stock_available,
        "summary": {"materials": len(materials),
                    "short": sum(1 for x in materials if x["status"] == "short"),
                    "no_stock": sum(1 for x in materials if x["status"] == "no_stock"),
                    "blocking": len(blocking) if stock_available else 0},
    }


_LINES_SQL = """
    SELECT l.plan_line_id, l.plan_id, l.fg_sku_name, l.bom_id,
           l.planned_qty_kg, l.planned_qty_units, p.status AS plan_status
      FROM production_plan_line_v2 l
      JOIN production_plan_v2 p ON p.plan_id = l.plan_id
     WHERE {where}
     ORDER BY l.plan_id, l.plan_line_id
"""


def _empty() -> dict[str, Any]:
    return {"materials": [], "lines": [], "notes": [], "stock_available": True,
            "gate_types": sorted(gate_types()), "blocked": False,
            "summary": {"materials": 0, "short": 0, "no_stock": 0, "blocking": 0}}


async def check_plan_materials(conn, plan_ids: list[int]) -> dict:
    """The check for every line of these process orders (the review table)."""
    ids = [int(p) for p in (plan_ids or []) if p is not None]
    if not ids:
        return _empty()
    lines = await conn.fetch(_LINES_SQL.format(where="l.plan_id = ANY($1::bigint[])"), ids)
    return await _compute(conn, list(lines))


async def check_lines(conn, plan_line_ids: Iterable[int],
                      qty_by_line: Optional[dict[int, tuple]] = None) -> dict:
    """The check for these lines only, optionally at the quantity being carded."""
    ids = sorted({int(p) for p in (plan_line_ids or []) if p is not None})
    if not ids:
        return _empty()
    lines = await conn.fetch(_LINES_SQL.format(where="l.plan_line_id = ANY($1::bigint[])"), ids)
    return await _compute(conn, list(lines), qty_by_line)


def _qty(v: float, unit: str) -> str:
    return f"{v:,.3f}".rstrip("0").rstrip(".") + f" {unit}"


async def shortage_refusal(conn, plan_line_ids: Iterable[int],
                           qty_by_line: Optional[dict[int, tuple]] = None) -> Optional[dict]:
    """None when the job cards may be created; else the refusal
    {"error": "material_short", "message", "shortages": [...]}.

    Blocks on the material types in settings.MATERIAL_GATE_TYPES (RM today; PM
    once its stock is in Stock Take). Does NOT block when Stock Take cannot be
    read at all: a database without its tables would otherwise stop every job
    card with a shortage that says nothing true.
    """
    if not gate_types():
        return None
    check = await check_lines(conn, plan_line_ids, qty_by_line)
    if not check["blocked"]:
        return None
    gated = set(check["gate_types"])
    short = [m for m in check["materials"] if m["short_by"] > 0 and m["item_type"] in gated]
    parts = []
    for m in short[:6]:
        have = f"{_qty(m['in_stock'], m['unit'])} in stock" if m["in_stock"] > 0 else "none in stock"
        parts.append(f"{m['material']}: needs {_qty(m['needed'], m['unit'])}, {have}, "
                     f"short by {_qty(m['short_by'], m['unit'])}")
    more = f" and {len(short) - 6} more" if len(short) > 6 else ""
    return {
        "error": "material_short",
        "message": ("Job cards were not created: material is short in Stock Take. "
                    + "; ".join(parts) + more
                    + ". Request it from Stores on the process order, and create the job cards "
                      "once it is issued or back in stock."),
        "shortages": [{"material": m["material"], "item_type": m["item_type"], "unit": m["unit"],
                       "needed": m["needed"], "issued_to_order": m["issued_to_order"],
                       "in_stock": m["in_stock"], "short_by": m["short_by"]} for m in short],
    }
