"""The Demand page: RM needed for the SOs still pending, against Stock Take.

Design: docs/superpowers/specs/2026-12-08-demand-material-availability-design.md.
A tracking read only; nothing here writes.

Per FG article on the pending SO lines (pending = ordered - invoiced, the same
figure as the Pending Orders screen), in kg:

    pending        the SO lines' pending kg ("Total Kg"; lines with no kg per
                   unit are listed apart, they cannot be added up)
    - FG stock     Stock Take items typed FG whose name matches the FG
    - SFG stock    Stock Take items (any type) matching the FG's canonical SFG
                   name from sfg_canonical_map
    = to make      x the FG's active BOM's RM lines -> RM needed

and per RM material:  to order = needed - in stock - on order (open POs).

SO lines that sell an RM as it is (so_line.item_type 'rm') are RM demand
directly: no FG/SFG step and no BOM.

BOM scaling follows job cards (job_card_v2.resolve_bom_multiplier), because
that is what the floor's indents already use: when the FG's all_sku.uom (kg per
pack) is not 1, a BOM quantity is per pack, so the multiplier is the number of
packs (kg / uom); otherwise it is the kg. need = multiplier x quantity_per_unit
/ (1 - loss%/100), as in fulfillment_v2.

Names are matched by cosine similarity (name_match). EVERY STOCK ITEM IS
COUNTED ONCE: each Stock Take item goes to the single FG, SFG or RM name it
scores highest against (FG names only take items typed FG; ties go FG, then
SFG, then RM, then alphabetical). Each open PO line goes to the one RM name it
matches best. A name's stock is then shared out among the FG rows needing it,
largest need first.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Iterable

from app.core.helpers import normalise_key

from . import name_match
from .name_match import NameIndex, normalise

log = logging.getLogger(__name__)

SO_TYPES = ("all", "customer", "internal")
_INTERNAL = re.compile(r"\binternal\b", re.I)
_CATEGORY_ORDER = {"fg": 0, "sfg": 1, "rm": 2}
_NOT_COSTED = ("no_kg", "no_bom", "no_rm_lines")


def is_internal(customer) -> bool:
    """Candor's own SOs, booked to 'Candor Foods Pvt Ltd (Internal SO)'."""
    return bool(_INTERNAL.search(str(customer or "")))


def sfg_norm(fg_name) -> str:
    """The key sfg_canonical_map.fg_norm holds (sfg_canonical._norm)."""
    return normalise_key(fg_name or "").lower().strip()


def filter_rows(rows: Iterable[dict], *, company: str = "", so_type: str = "all") -> list[dict]:
    """Pending rows of one company ('' = all) and SO type (all/customer/internal)."""
    want = (company or "").strip().upper()
    out = []
    for r in rows:
        if want and str(r.get("Company") or "").strip().upper() != want:
            continue
        internal = is_internal(r.get("Customer Name"))
        if so_type == "customer" and internal or so_type == "internal" and not internal:
            continue
        out.append(r)
    return out


def _r3(v: float) -> float:
    return round(float(v or 0), 3)


def _iso(v) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


class _Fg:
    """One FG article of one company, and what the calculation found for it."""

    def __init__(self, fid: int, name: str, company: str, direct: bool):
        self.id = fid
        self.name = name
        self.company = company
        self.direct = direct
        self.key = normalise(name)
        self.so_lines: list[dict] = []
        self.pending_kg = 0.0
        self.no_kg_lines = 0
        self.fg_used = 0.0
        self.fg_items: list[dict] = []
        self.sfg_name: str | None = None
        self.sfg_status = "map_unavailable"
        self.sfg_used = 0.0
        self.sfg_items: list[dict] = []
        self.bom: dict | None = None
        self.rm: list[dict] = []
        self.issues: list[str] = []

    @property
    def after_fg(self) -> float:
        return max(0.0, self.pending_kg - self.fg_used)

    @property
    def to_make(self) -> float:
        return max(0.0, self.after_fg - self.sfg_used)


def _group(rows: list[dict], line_types: dict) -> list[_Fg]:
    groups: dict[tuple, _Fg] = {}
    for r in rows:
        name = str(r.get("Description") or "").strip()
        if not name:
            continue
        company = str(r.get("Company") or "").strip().upper()
        direct = str(line_types.get(r.get("so_line_id")) or "").strip().lower() == "rm"
        k = (company, normalise(name), direct)
        g = groups.get(k)
        if g is None:
            g = groups[k] = _Fg(len(groups), name, company, direct)
        kg = r.get("Total Kg") if r.get("Uom") is not None else None
        if kg is None:
            g.no_kg_lines += 1
        else:
            g.pending_kg += float(kg)
        g.so_lines.append({
            "so_line_id": r.get("so_line_id"),
            "so_no": r.get("SO No"),
            "order_date": _iso(r.get("Order Date")),
            "customer": r.get("Customer Name"),
            "pending_qty": r.get("Pending Qty."),
            "units": r.get("UNITS/KGS"),
            "kg": None if kg is None else _r3(kg),
            "internal": is_internal(r.get("Customer Name")),
        })
    return list(groups.values())


def _sfg_lookup(sfg_rows: list[dict] | None):
    by_entity: dict[tuple[str, str], str | None] = {}
    by_fg: dict[str, str | None] = {}
    for r in sfg_rows or []:
        ent = str(r.get("entity") or "").strip().lower()
        fn = str(r.get("fg_norm") or "")
        name = (r.get("sfg_name") or "").strip() or None
        by_entity[(ent, fn)] = name
        if fn not in by_fg or (by_fg[fn] is None and name):
            by_fg[fn] = name

    def lookup(fg_name: str, entity: str) -> tuple[str, str | None]:
        if sfg_rows is None:
            return "map_unavailable", None
        fn = sfg_norm(fg_name)
        if (entity, fn) in by_entity:
            name = by_entity[(entity, fn)]
        elif fn in by_fg:
            name = by_fg[fn]
        else:
            return "not_in_map", None
        return ("mapped", name) if name else ("no_sfg", None)
    return lookup


def _bom_picker(boms: list[dict]):
    by_norm: dict[str, list[dict]] = defaultdict(list)
    for b in boms:
        n = normalise(b.get("fg_sku_name"))
        if n:
            by_norm[n].append(b)
    index = NameIndex(b.get("fg_sku_name") for b in boms)

    def pick(fg_name: str, entity: str) -> tuple[dict, float] | None:
        n = normalise(fg_name)
        found, score = by_norm.get(n), 1.0
        if not found:
            hit = index.best(fg_name)
            if not hit:
                return None
            found, score = by_norm[normalise(hit[0])], hit[1]
        best = sorted(found, key=lambda b: (
            str(b.get("entity") or "").lower() != entity,
            -int(b.get("version") or 0), -int(b.get("bom_id") or 0)))[0]
        return best, score
    return pick


def _assign_stock(stock: list[dict], indexes: dict[str, NameIndex]) -> dict[tuple[str, str], list[dict]]:
    """Each stock item (kg > 0) to the one target name it scores highest on."""
    pools: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for item in stock:
        kg = float(item.get("kg") or 0)
        if kg <= 0:
            continue
        is_fg = str(item.get("type") or "").strip().upper() == "FG"
        choices = []
        for cat, idx in indexes.items():
            if cat == "fg" and not is_fg:
                continue
            hit = idx.best(item.get("name"))
            if hit:
                choices.append((-hit[1], _CATEGORY_ORDER[cat], hit[0].lower(), cat, hit))
        if not choices:
            continue
        _, _, _, cat, (target, sc) = min(choices)
        pools[(cat, normalise(target))].append(
            {"name": item.get("name"), "type": item.get("type"), "kg": _r3(kg), "score": sc})
    return pools


def _share(groups: list[_Fg], pool_kg: float, need, give) -> None:
    """Hand pool_kg to the groups, largest need first (ties by company)."""
    left = pool_kg
    for g in sorted(groups, key=lambda g: (-need(g), g.company, g.id)):
        used = min(need(g), left)
        give(g, used)
        left -= used


def build_demand(rows: list[dict], *, stock: list[dict], boms: list[dict], po_lines: list[dict],
                 sfg_rows: list[dict] | None, line_types: dict, fg_uom: dict) -> dict[str, Any]:
    """The page's whole answer from already-fetched inputs (see the module docstring).

    rows       pending_orders.pending_rows output, already filtered
    stock      [{name, type, kg}] Stock Take Fresh Stock per item
    boms       [{bom_id, fg_sku_name, entity, version, lines: [{material, item_type, qty, loss_pct, uom}]}]
    po_lines   [{transaction_no, po_number, po_date, vendor, sku_name, open_kg}]
    sfg_rows   sfg_canonical_map rows [{entity, fg_norm, sfg_name}], None when the table is missing
    line_types {so_line_id: so_line.item_type}
    fg_uom     {fg name lower-cased: all_sku.uom}
    """
    groups = _group(rows, line_types)
    fg_groups = [g for g in groups if not g.direct]
    sfg_of = _sfg_lookup(sfg_rows)
    pick_bom = _bom_picker(boms)

    # Names to match stock against: FG names, their SFGs, every RM that a
    # chosen BOM lists, and RM sold as it is.
    rm_names: list[str] = []
    for g in groups:
        if g.direct:
            rm_names.append(g.name)
            continue
        g.sfg_status, g.sfg_name = sfg_of(g.name, g.company.lower())
        picked = pick_bom(g.name, g.company.lower())
        if picked:
            b, sc = picked
            uom = fg_uom.get(str(b.get("fg_sku_name") or "").strip().lower(),
                             fg_uom.get(g.name.strip().lower()))
            try:
                uom = float(uom) if uom is not None else None
            except (TypeError, ValueError):
                uom = None
            per_pack = uom is not None and uom > 0 and abs(uom - 1.0) >= 1e-9
            g.bom = {"bom_id": b.get("bom_id"), "fg_sku_name": b.get("fg_sku_name"),
                     "entity": b.get("entity"), "version": b.get("version"), "score": sc,
                     "basis": "units" if per_pack else "kg", "fg_uom": uom,
                     "lines": [ln for ln in b.get("lines") or []
                               if str(ln.get("item_type") or "").strip().lower() == "rm"]}
            rm_names.extend(ln.get("material") for ln in g.bom["lines"])

    indexes = {"fg": NameIndex(g.name for g in fg_groups),
               "sfg": NameIndex(g.sfg_name for g in fg_groups if g.sfg_name),
               "rm": NameIndex(rm_names)}
    pools = _assign_stock(stock, indexes)

    # FG stock, then SFG stock, shared out per name.
    by_fg: dict[str, list[_Fg]] = defaultdict(list)
    for g in fg_groups:
        by_fg[g.key].append(g)
    for key, gs in by_fg.items():
        items = pools.get(("fg", key), [])
        for g in gs:
            g.fg_items = items

        def give_fg(g, used):
            g.fg_used = used
        _share(gs, sum(i["kg"] for i in items), lambda g: g.pending_kg, give_fg)

    by_sfg: dict[str, list[_Fg]] = defaultdict(list)
    for g in fg_groups:
        if g.sfg_name:
            by_sfg[normalise(g.sfg_name)].append(g)
    for key, gs in by_sfg.items():
        items = pools.get(("sfg", key), [])
        for g in gs:
            g.sfg_items = items

        def give_sfg(g, used):
            g.sfg_used = used
        _share(gs, sum(i["kg"] for i in items), lambda g: g.after_fg, give_sfg)

    # RM needed, per material.
    materials: dict[str, dict] = {}

    def material(name: str) -> dict:
        key = normalise(name)
        m = materials.get(key)
        if m is None:
            m = materials[key] = {"key": key, "name": name, "needed_kg": 0.0, "fgs": []}
        return m

    for g in groups:
        if g.no_kg_lines:
            g.issues.append(f"{g.no_kg_lines} SO line{'s' if g.no_kg_lines != 1 else ''} with no kg "
                            "per unit, not counted")
        if g.direct:
            if g.pending_kg > 0:
                m = material(g.name)
                m["needed_kg"] += g.pending_kg
                m["fgs"].append({"fg_id": g.id, "name": g.name, "company": g.company,
                                 "need_kg": _r3(g.pending_kg), "direct": True})
            continue
        if not g.bom:
            continue
        fg_uom_v = g.bom["fg_uom"]
        mult = g.to_make / fg_uom_v if g.bom["basis"] == "units" else g.to_make
        for ln in g.bom["lines"]:
            qty = float(ln.get("qty") or 0)
            loss = float(ln.get("loss_pct") or 0)
            if loss >= 100:
                g.issues.append(f"BOM line {ln.get('material')}: loss {loss:g}% leaves nothing, not counted")
                continue
            need = mult * qty / (1 - loss / 100)
            g.rm.append({"material": ln.get("material"), "key": normalise(ln.get("material")),
                         "qty_per_unit": qty, "loss_pct": loss, "uom": ln.get("uom"),
                         "need_kg": _r3(need)})
            if need > 0:
                m = material(ln.get("material"))
                m["needed_kg"] += need
                m["fgs"].append({"fg_id": g.id, "name": g.name, "company": g.company,
                                 "need_kg": _r3(need), "direct": False})

    # Open POs, each line to its best RM.
    orders: dict[str, list[dict]] = defaultdict(list)
    for p in po_lines:
        open_kg = float(p.get("open_kg") or 0)
        if open_kg <= 0:
            continue
        hit = indexes["rm"].best(p.get("sku_name"))
        if hit:
            orders[normalise(hit[0])].append({
                "transaction_no": p.get("transaction_no"), "po_number": p.get("po_number"),
                "po_date": _iso(p.get("po_date")), "vendor": p.get("vendor"),
                "sku_name": p.get("sku_name"), "open_kg": _r3(open_kg), "score": hit[1]})

    out_materials = []
    for key, m in materials.items():
        if m["needed_kg"] <= 0:
            continue
        stock_items = pools.get(("rm", key), [])
        order_items = sorted(orders.get(key, []), key=lambda o: (str(o["po_date"] or ""), o["transaction_no"] or ""))
        in_stock = sum(i["kg"] for i in stock_items)
        on_order = sum(o["open_kg"] for o in order_items)
        out_materials.append({
            "key": key, "name": m["name"],
            "needed_kg": _r3(m["needed_kg"]), "in_stock_kg": _r3(in_stock), "on_order_kg": _r3(on_order),
            "to_order_kg": _r3(max(0.0, m["needed_kg"] - in_stock - on_order)),
            "stock": stock_items, "orders": order_items,
            "fgs": sorted(m["fgs"], key=lambda f: (-f["need_kg"], f["name"])),
        })
    out_materials.sort(key=lambda m: (-m["to_order_kg"], -m["needed_kg"], m["name"].lower()))

    out_fgs = []
    for g in groups:
        if g.direct:
            status = "rm_direct" if g.pending_kg > 0 else "no_kg"
        elif g.pending_kg <= 0:
            status = "no_kg"
        elif g.to_make <= 0:
            status = "covered"
        elif not g.bom:
            status = "no_bom"
        elif not g.bom["lines"]:
            status = "no_rm_lines"
        else:
            status = "ok"
        bom = None if not g.bom else {k: v for k, v in g.bom.items() if k != "lines"}
        out_fgs.append({
            "id": g.id, "name": g.name, "company": g.company, "status": status,
            "pending_kg": _r3(g.pending_kg), "no_kg_lines": g.no_kg_lines,
            "so_lines": g.so_lines,
            "fg_stock": {"used_kg": _r3(g.fg_used), "items": g.fg_items},
            "sfg": {"name": g.sfg_name, "status": "rm_direct" if g.direct else g.sfg_status,
                    "used_kg": _r3(g.sfg_used), "items": g.sfg_items},
            "to_make_kg": _r3(g.pending_kg if g.direct else g.to_make),
            "bom": bom, "rm": g.rm, "issues": g.issues,
        })
    out_fgs.sort(key=lambda f: (-f["pending_kg"], f["name"].lower(), f["company"]))

    not_costed = [f for f in out_fgs if f["status"] in _NOT_COSTED]
    return {
        "notes": [],
        "threshold": name_match.THRESHOLD,
        "summary": {
            "fg_articles": len(out_fgs),
            "so_lines": sum(len(f["so_lines"]) for f in out_fgs),
            "pending_kg": _r3(sum(f["pending_kg"] for f in out_fgs)),
            "fg_stock_used_kg": _r3(sum(f["fg_stock"]["used_kg"] for f in out_fgs)),
            "sfg_stock_used_kg": _r3(sum(f["sfg"]["used_kg"] for f in out_fgs)),
            "to_make_kg": _r3(sum(f["to_make_kg"] for f in out_fgs)),
            "not_costed": len(not_costed),
            "not_costed_kg": _r3(sum(f["to_make_kg"] for f in not_costed)),
            "materials": len(out_materials),
            "materials_to_order": sum(1 for m in out_materials if m["to_order_kg"] > 0),
            # kg over every RM row; to_order_kg adds the rows' own figures, so
            # one RM's spare stock never lowers another's.
            "needed_kg": _r3(sum(m["needed_kg"] for m in out_materials)),
            "in_stock_kg": _r3(sum(m["in_stock_kg"] for m in out_materials)),
            "on_order_kg": _r3(sum(m["on_order_kg"] for m in out_materials)),
            "to_order_kg": _r3(sum(m["to_order_kg"] for m in out_materials)),
            "sfg_map": sfg_rows is not None,
        },
        "materials": out_materials,
        "fgs": out_fgs,
    }


# ── Reads ────────────────────────────────────────────────────────────────────

_LINE_TYPES_SQL = "SELECT so_line_id, item_type FROM so_line WHERE so_line_id = ANY($1::int[])"

# Active BOMs with their lines; a header with no lines still comes back once.
_BOMS_SQL = """
SELECT h.bom_id, h.fg_sku_name, h.entity, h.version,
       l.material_sku_name, l.item_type, l.quantity_per_unit, l.loss_pct, l.uom
  FROM bom_header h
  LEFT JOIN bom_line l ON l.bom_id = h.bom_id
 WHERE h.is_active
 ORDER BY h.bom_id, l.line_number
"""

_FG_UOM_SQL = """
SELECT lower(btrim(particulars)) AS name, uom
  FROM all_sku
 WHERE lower(btrim(particulars)) = ANY($1::text[]) AND uom IS NOT NULL
"""

# Open PO lines: not deleted, nothing or part received; what is still to come
# is the ordered weight less the boxes' net weight so far.
_OPEN_PO_SQL = """
SELECT h.transaction_no, h.po_number, h.po_date, h.vendor_supplier_name AS vendor,
       l.sku_name, l.po_weight - COALESCE(b.received, 0) AS open_kg
  FROM po_line l
  JOIN po_header h ON h.transaction_no = l.transaction_no
  LEFT JOIN (SELECT transaction_no, line_number, SUM(net_weight) AS received
               FROM po_box GROUP BY transaction_no, line_number) b
         ON b.transaction_no = l.transaction_no AND b.line_number = l.line_number
 WHERE h.deleted_at IS NULL
   AND lower(COALESCE(h.status, 'pending')) IN ('pending', 'partially received')
   AND l.po_weight > COALESCE(b.received, 0)
   AND ($1 = '' OR lower(h.entity) = $1)
"""


async def _fetch_sfg_rows(conn) -> list[dict] | None:
    if await conn.fetchval("SELECT to_regclass('sfg_canonical_map')") is None:
        return None
    return [dict(r) for r in await conn.fetch("SELECT entity, fg_norm, sfg_name FROM sfg_canonical_map")]


async def _fetch_boms(conn) -> list[dict]:
    boms: dict[int, dict] = {}
    for r in await conn.fetch(_BOMS_SQL):
        b = boms.get(r["bom_id"])
        if b is None:
            b = boms[r["bom_id"]] = {"bom_id": r["bom_id"], "fg_sku_name": r["fg_sku_name"],
                                     "entity": r["entity"], "version": r["version"], "lines": []}
        if r["material_sku_name"]:
            b["lines"].append({"material": r["material_sku_name"], "item_type": r["item_type"],
                               "qty": float(r["quantity_per_unit"] or 0),
                               "loss_pct": float(r["loss_pct"] or 0), "uom": r["uom"]})
    return list(boms.values())


async def fetch_demand(conn, *, company: str = "", so_type: str = "all") -> dict[str, Any]:
    """The Demand page for one company ('' = all) and SO type, read from the database."""
    from app.modules.stock_take.services import latest_stock_service
    from . import pending_orders

    lines, dispatches, plans, _ = await pending_orders.fetch_inputs(conn)
    today = date.today()
    rows = pending_orders.pending_rows(lines, dispatches, plans, today, include_dispatched=False)
    rows = filter_rows(rows, company=company, so_type=so_type)

    ids = [r["so_line_id"] for r in rows]
    line_types = {r["so_line_id"]: r["item_type"] for r in await conn.fetch(_LINE_TYPES_SQL, ids)}
    boms = await _fetch_boms(conn)
    names = {str(b["fg_sku_name"] or "").strip().lower() for b in boms}
    names |= {str(r.get("Description") or "").strip().lower() for r in rows}
    fg_uom = {r["name"]: float(r["uom"]) for r in await conn.fetch(_FG_UOM_SQL, sorted(names))}
    sfg_rows = await _fetch_sfg_rows(conn)
    stock = await latest_stock_service.fetch_item_totals(conn)
    po_lines = [dict(r) for r in await conn.fetch(_OPEN_PO_SQL, (company or "").strip().lower())]

    out = build_demand(rows, stock=stock or [], boms=boms, po_lines=po_lines,
                       sfg_rows=sfg_rows, line_types=line_types, fg_uom=fg_uom)
    if sfg_rows is None:
        out["notes"].append("The SFG map (sfg_canonical_map) is not on this database, "
                            "so no SFG stock was taken off.")
    if stock is None:
        out["notes"].append("Stock Take's tables are not on this database, so every stock figure is 0.")
    return out
