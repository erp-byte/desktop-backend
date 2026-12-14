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
COUNTED ONCE: each Stock Take item goes to the single FG, in-house item, SFG or
RM name it scores highest against (top-level FG names only take items typed FG;
ties go FG, in-house, SFG, RM, then alphabetical). Each open PO line goes to
the one RM name it matches best. A name's stock is then shared out among the
rows needing it, largest need first.

THE CHAIN (added 14 Dec 2026, the user's request). An FG's BOM often names an
item Candor makes itself (a semi-finished bar, roasted bulk, a 100 g pack in a
hamper), and that item has its own BOM and, usually, an internal SO. Such a
line is not RM to order: the item gets its own row, linked to the FGs needing
it, and its own BOM gives the RM, level after level. A line's item is "made in
house" when it has an active BOM and all_sku types it FG/SFG (or not at all),
or when it has an internal SO; a bought RM that merely has a BOM stays RM.

An item's INTERNAL SO and what its customer SOs and parent FGs need of it are
the same demand (the internal SO is Candor's order to make it), so the row
counts the larger of the two, never both: demand = max(customer SOs + parent
FGs' need, internal SOs). The same holds for an RM sold as it is on an internal
SO. The Pending FG figure still adds up the SO lines as they stand.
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
_CATEGORY_ORDER = {"fg": 0, "made": 1, "sfg": 2, "rm": 3}
_NOT_COSTED = ("no_kg", "no_bom", "no_rm_lines")
_MADE_TYPES = frozenset({"fg", "sfg"})
# BOM lines entered in grams (32 on RDS, e.g. "20 gm" per kg of namkeen).
_GRAMS = frozenset({"g", "gm", "gms", "gram", "grams", "gr", "grm"})
# A BOM whose RM lines add up to more than this many kg per kg of what it makes
# is flagged: a hamper's "1 kg" per 100 g pack reads 10x the real need.
_RATIO_FLAG = 1.5
_CHAIN_NOTE = ("Items made in-house (SFGs, bulk, packs inside hampers) are followed to their own BOM "
               "instead of being listed as RM to order, and an item's internal SO counts as the same "
               "demand as the customer SOs and FG articles needing it: the larger is counted, not both.")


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


def _kg(v: float) -> str:
    """kg for a note: 1,234.5 (no trailing zeros, no exponent)."""
    return f"{_r3(v):,.3f}".rstrip("0").rstrip(".")


def _line_kg(qty, uom) -> float:
    q = float(qty or 0)
    return q / 1000 if str(uom or "").strip().lower() in _GRAMS else q


def _iso(v) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


class _Fg:
    """One article of one company: an FG on the SOs, an item made in-house that
    an FG's BOM needs, or both; and what the calculation found for it."""

    def __init__(self, fid: int, name: str, company: str, direct: bool):
        self.id = fid
        self.name = name
        self.company = company
        self.direct = direct
        self.key = normalise(name)
        self.so_lines: list[dict] = []
        self.pending_kg = 0.0      # the SO lines' kg as they stand
        self.cust_kg = 0.0         # ... of which customer SOs
        self.int_kg = 0.0          # ... of which internal SOs
        self.parent_kg = 0.0       # what parent FGs' BOMs need of it
        self.parents: list[dict] = []
        self.has_parent = False    # some BOM in the chain names it (static)
        self.lines_plan: list[tuple[dict, "_Fg | None"]] = []  # BOM rm line -> child row or None (RM)
        self.demand = 0.0
        self.counted: float | None = None  # direct RM rows: kg counted after linking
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
        return max(0.0, self.demand - self.fg_used)

    @property
    def to_make(self) -> float:
        return max(0.0, self.after_fg - self.sfg_used)


def _group(rows: list[dict], line_types: dict, made) -> list[_Fg]:
    groups: dict[tuple, _Fg] = {}
    for r in rows:
        name = str(r.get("Description") or "").strip()
        if not name:
            continue
        company = str(r.get("Company") or "").strip().upper()
        key = normalise(name)
        # An item made in-house is costed through its BOM even when the SO
        # line sells it typed RM (roasted seeds on an internal SO).
        direct = (str(line_types.get(r.get("so_line_id")) or "").strip().lower() == "rm"
                  and not made(key))
        k = (company, key, direct)
        g = groups.get(k)
        if g is None:
            g = groups[k] = _Fg(len(groups), name, company, direct)
        kg = r.get("Total Kg") if r.get("Uom") is not None else None
        internal = is_internal(r.get("Customer Name"))
        if kg is None:
            g.no_kg_lines += 1
        else:
            g.pending_kg += float(kg)
            if internal:
                g.int_kg += float(kg)
            else:
                g.cust_kg += float(kg)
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


def build_demand(rows: list[dict], *, stock: list[dict], boms: list[dict], po_lines: list[dict],
                 sfg_rows: list[dict] | None, line_types: dict, fg_uom: dict,
                 sku_types: dict[str, set] | None = None,
                 internal_articles: Iterable[str] | None = None) -> dict[str, Any]:
    """The page's whole answer from already-fetched inputs (see the module docstring).

    rows       pending_orders.pending_rows output, already filtered
    stock      [{name, type, kg}] Stock Take Fresh Stock per item
    boms       [{bom_id, fg_sku_name, entity, version, lines: [{material, item_type, qty, loss_pct, uom}]}]
    po_lines   [{transaction_no, po_number, po_date, vendor, sku_name, open_kg}]
    sfg_rows   sfg_canonical_map rows [{entity, fg_norm, sfg_name}], None when the table is missing
    line_types {so_line_id: so_line.item_type}
    fg_uom     {fg name lower-cased: all_sku.uom}
    sku_types  {name_match.normalise(all_sku.particulars): {item_type, ...}}; None = unknown,
               then only an internal SO marks an item as made in-house
    internal_articles  names on internal SOs before the SO-type filter (default: from rows),
               so "made in-house" does not change with the filter
    """
    sfg_of = _sfg_lookup(sfg_rows)
    pick_bom = _bom_picker(boms)
    bom_keys = {normalise(b.get("fg_sku_name")) for b in boms if b.get("lines")}
    if internal_articles is None:
        internal_articles = [r.get("Description") for r in rows if is_internal(r.get("Customer Name"))]
    internal_keys = {normalise(str(n or "")) for n in internal_articles}

    def made(key: str) -> bool:
        if key not in bom_keys:
            return False
        if key in internal_keys:
            return True
        if sku_types is None:
            return False
        t = sku_types.get(key)
        return t is None or bool(t & _MADE_TYPES)

    groups = _group(rows, line_types, made)
    directs = [g for g in groups if g.direct]
    nodes: dict[tuple[str, str], _Fg] = {(g.company, g.key): g for g in groups if not g.direct}
    next_id = len(groups)

    def attach_bom(g: _Fg) -> None:
        g.sfg_status, g.sfg_name = sfg_of(g.name, g.company.lower())
        picked = pick_bom(g.name, g.company.lower())
        if not picked:
            return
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

    # The chain: every row's BOM lines, a line naming an item made in-house
    # becoming that item's own row (one per company), as deep as it goes.
    queue = list(nodes.values())
    i = 0
    while i < len(queue):
        g = queue[i]
        i += 1
        attach_bom(g)
        for ln in (g.bom or {}).get("lines", []):
            k = normalise(ln.get("material"))
            if not k or k == g.key or not made(k):
                g.lines_plan.append((ln, None))
                continue
            child = nodes.get((g.company, k))
            if child is None:
                child = nodes[(g.company, k)] = _Fg(next_id, str(ln.get("material")).strip(), g.company, False)
                next_id += 1
                queue.append(child)
            child.has_parent = True
            g.lines_plan.append((ln, child))

    # A BOM loop (A needs B, B needs A) is cut where it closes: that line is
    # counted as RM and the row says so.
    state: dict[int, int] = {}

    def visit(n: _Fg) -> None:
        state[n.id] = 1
        for idx, (ln, child) in enumerate(n.lines_plan):
            if child is None:
                continue
            if state.get(child.id) == 1:
                n.lines_plan[idx] = (ln, None)
                n.issues.append(f"BOM loop: {child.name} leads back to {n.name}; that line is counted as RM.")
            elif child.id not in state:
                visit(child)
        state[n.id] = 2

    for n in list(nodes.values()):
        if n.id not in state:
            visit(n)

    rm_names = [ln.get("material") for n in nodes.values() for ln, c in n.lines_plan if c is None]
    rm_names += [g.name for g in directs]
    roots = [n for n in nodes.values() if not n.has_parent]
    indexes = {"fg": NameIndex(n.name for n in roots),
               "made": NameIndex(n.name for n in nodes.values() if n.has_parent),
               "sfg": NameIndex(n.sfg_name for n in nodes.values() if n.sfg_name),
               "rm": NameIndex(rm_names)}
    pools = _assign_stock(stock, indexes)
    left = {k: sum(it["kg"] for it in items) for k, items in pools.items()}

    def take(pool: tuple[str, str], want: float) -> float:
        used = min(want, left.get(pool, 0.0))
        left[pool] = left.get(pool, 0.0) - used
        return used

    materials: dict[str, dict] = {}

    def material(name: str) -> dict:
        key = normalise(name)
        m = materials.get(key)
        if m is None:
            m = materials[key] = {"key": key, "name": name, "needed_kg": 0.0, "fgs": [],
                                  "int_direct": 0.0, "direct_rows": []}
        return m

    def pack_kg(child: _Fg) -> float | None:
        w = (child.bom or {}).get("fg_uom") or fg_uom.get(child.name.strip().lower())
        try:
            w = float(w) if w is not None else None
        except (TypeError, ValueError):
            return None
        return w if w and w > 0 and abs(w - 1.0) >= 1e-9 else None

    def line_kgs(n: _Fg, per_unit: float) -> dict[int, float]:
        """kg per unit for each BOM line of n (by id), after two fixes to the
        BOM as written: an RM the BOM lists beside an in-house item that is made
        of it is counted once, through that item (0 here); and pack lines of a
        box given in kg (1 kg of a 100 g pack) are read as pack counts when kg
        makes the box far heavier than it is and pack counts bring it close to
        its own weight (within the same 1.5x either way)."""
        inside: dict[str, str] = {}
        for ln, child in n.lines_plan:
            if child is not None and child.bom:
                for cl in child.bom["lines"]:
                    inside.setdefault(normalise(cl.get("material")), child.name)
        kgs: dict[int, float] = {}
        twice: dict[str, list[str]] = defaultdict(list)
        for ln, child in n.lines_plan:
            k = normalise(ln.get("material"))
            if child is None and k in inside:
                kgs[id(ln)] = 0.0
                twice[inside[k]].append(str(ln.get("material")))
            else:
                kgs[id(ln)] = _line_kg(ln.get("qty"), ln.get("uom"))
        for name, mats in twice.items():
            n.issues.append(f"Also in {name}'s own BOM, so counted there, not twice: " + ", ".join(mats))

        def per_kg(k: dict[int, float]) -> float:
            return sum(k[id(ln)] / (1 - float(ln.get("loss_pct") or 0) / 100)
                       for ln, _ in n.lines_plan if float(ln.get("loss_pct") or 0) < 100) / per_unit

        if per_kg(kgs) > _RATIO_FLAG:
            packs: dict[int, float] = {}
            read = []
            for ln, child in n.lines_plan:
                q = float(ln.get("qty") or 0)
                w = pack_kg(child) if child is not None else None
                if (w is not None and q >= 1 and abs(q - round(q)) < 1e-9
                        and str(ln.get("uom") or "").strip().lower() not in _GRAMS):
                    packs[id(ln)] = q * w
                    read.append(f"{child.name} {q:g} x {_kg(w)} kg")
            if packs and 1 / _RATIO_FLAG <= per_kg({**kgs, **packs}) <= _RATIO_FLAG:
                kgs.update(packs)
                n.issues.append("The BOM gives the packs inside this article in kg, which would make it far "
                                "heavier than it is, so they are read as pack counts: " + "; ".join(read)
                                + ". Fix the BOM's quantities.")
        ratio = per_kg(kgs)
        if ratio > _RATIO_FLAG:
            n.issues.append(f"This BOM's RM lines add up to {ratio:.2f} kg per kg of "
                            f"{n.name}; check the BOM's quantities (the RM here may be overstated).")
        return kgs

    def explode(n: _Fg) -> None:
        if not n.bom:
            return
        per_unit = n.bom["fg_uom"] if n.bom["basis"] == "units" else 1.0
        mult = n.to_make / per_unit
        kgs = line_kgs(n, per_unit)
        made_here = []
        for ln, child in n.lines_plan:
            qty = kgs[id(ln)]
            loss = float(ln.get("loss_pct") or 0)
            if loss >= 100:
                n.issues.append(f"BOM line {ln.get('material')}: loss {loss:g}% leaves nothing, not counted")
                continue
            need = mult * qty / (1 - loss / 100)
            n.rm.append({"material": ln.get("material"), "key": normalise(ln.get("material")),
                         "qty_per_unit": float(ln.get("qty") or 0), "loss_pct": loss, "uom": ln.get("uom"),
                         "need_kg": _r3(need)})
            if need <= 0:
                continue
            if child is not None:
                child.parent_kg += need
                child.parents.append({"id": n.id, "name": n.name, "need_kg": need})
                made_here.append(f"{child.name} {_kg(need)} kg")
                continue
            m = material(ln.get("material"))
            m["needed_kg"] += need
            m["fgs"].append({"fg_id": n.id, "name": n.name, "company": n.company,
                             "need_kg": _r3(need), "direct": False})
        if made_here:
            n.issues.append("Made in-house, costed on its own row: " + "; ".join(made_here))

    # Parents before children (a row's demand needs every parent's), each wave
    # largest demand first so shared stock goes where most is needed.
    indeg = defaultdict(int)
    for n in nodes.values():
        for _, c in n.lines_plan:
            if c is not None:
                indeg[c.id] += 1
    wave = [n for n in nodes.values() if indeg[n.id] == 0]
    while wave:
        for n in wave:
            n.demand = max(n.cust_kg + n.parent_kg, n.int_kg)
        for n in sorted(wave, key=lambda n: (-n.demand, n.company, n.id)):
            own = ("made" if n.has_parent else "fg", n.key)
            n.fg_items = pools.get(own, [])
            n.fg_used = take(own, n.demand)
            if n.sfg_name:
                sk = ("sfg", normalise(n.sfg_name))
                n.sfg_items = pools.get(sk, [])
                n.sfg_used = take(sk, n.after_fg)
            explode(n)
        nxt = []
        for n in wave:
            for _, c in n.lines_plan:
                if c is not None:
                    indeg[c.id] -= 1
                    if indeg[c.id] == 0:
                        nxt.append(c)
        wave = nxt

    for n in nodes.values():
        if n.parents:
            n.issues.insert(0, "Needed for " + "; ".join(f"{p['name']} ({_kg(p['need_kg'])} kg)" for p in n.parents))
        other = n.cust_kg + n.parent_kg
        if n.int_kg > 0 and other > 0:
            n.issues.append(f"The internal SO ({_kg(n.int_kg)} kg) and the customer SOs / FG articles needing "
                            f"this item ({_kg(other)} kg) are the same demand: the larger, {_kg(n.demand)} kg, "
                            "is counted, not both.")

    # RM sold as it is. Internal SOs for an RM overlap what FGs and customers
    # need of it: the larger counts.
    for g in directs:
        if g.no_kg_lines:
            g.issues.append(f"{g.no_kg_lines} SO line{'s' if g.no_kg_lines != 1 else ''} with no kg "
                            "per unit, not counted")
        if g.pending_kg <= 0:
            continue
        m = material(g.name)
        m["needed_kg"] += g.cust_kg
        m["int_direct"] += g.int_kg
        entry = {"fg_id": g.id, "name": g.name, "company": g.company,
                 "need_kg": _r3(g.pending_kg), "direct": True}
        m["fgs"].append(entry)
        m["direct_rows"].append((g, entry))
    for m in materials.values():
        if m["int_direct"] <= 0:
            continue
        other = m["needed_kg"]
        extra = max(0.0, m["int_direct"] - other)
        share = extra / m["int_direct"]
        for g, entry in m["direct_rows"]:
            g.counted = g.cust_kg + g.int_kg * share
            entry["need_kg"] = _r3(g.counted)
            if g.int_kg > 0 and other > 0:
                g.issues.append(f"The internal SO ({_kg(m['int_direct'])} kg) and the FG articles / customer SOs "
                                f"needing this RM ({_kg(other)} kg) are the same demand: the larger, "
                                f"{_kg(max(other, m['int_direct']))} kg, is counted, not both.")
        m["needed_kg"] += extra

    for n in nodes.values():
        if n.no_kg_lines:
            n.issues.append(f"{n.no_kg_lines} SO line{'s' if n.no_kg_lines != 1 else ''} with no kg "
                            "per unit, not counted")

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
    to_make_total = 0.0
    for g in directs:
        counted = g.pending_kg if g.counted is None else g.counted
        to_make_total += counted
        out_fgs.append(_fg_out(g, "rm_direct" if g.pending_kg > 0 else "no_kg", g.pending_kg, counted))
    for n in nodes.values():
        if not n.so_lines and n.demand <= 0:
            continue  # an in-house item nothing needs now
        if n.demand <= 0:
            status = "no_kg"
        elif n.to_make <= 0:
            status = "covered"
        elif not n.bom:
            status = "no_bom"
        elif not n.bom["lines"]:
            status = "no_rm_lines"
        else:
            status = "ok"
        # The summary's To make counts each kg once: a row's own share only,
        # not the part its parent FGs already count.
        own = max(0.0, n.demand - n.parent_kg)
        to_make_total += n.to_make * (own / n.demand) if n.demand > 0 else 0.0
        out_fgs.append(_fg_out(n, status, n.demand, n.to_make))
    out_fgs.sort(key=lambda f: (-f["pending_kg"], f["name"].lower(), f["company"]))

    not_costed = [f for f in out_fgs if f["status"] in _NOT_COSTED]
    chained = any(n.has_parent for n in nodes.values()) or any(n.int_kg > 0 and n.cust_kg > 0 for n in nodes.values())
    return {
        "notes": [_CHAIN_NOTE] if chained else [],
        "threshold": name_match.THRESHOLD,
        "summary": {
            "fg_articles": sum(1 for f in out_fgs if f["so_lines"]),
            "so_lines": sum(len(f["so_lines"]) for f in out_fgs),
            "pending_kg": _r3(sum(g.pending_kg for g in groups)),
            "fg_stock_used_kg": _r3(sum(f["fg_stock"]["used_kg"] for f in out_fgs)),
            "sfg_stock_used_kg": _r3(sum(f["sfg"]["used_kg"] for f in out_fgs)),
            "to_make_kg": _r3(to_make_total),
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


def _fg_out(g: _Fg, status: str, pending: float, to_make: float) -> dict:
    bom = None if not g.bom else {k: v for k, v in g.bom.items() if k != "lines"}
    return {
        "id": g.id, "name": g.name, "company": g.company, "status": status,
        "pending_kg": _r3(pending), "no_kg_lines": g.no_kg_lines,
        "so_lines": g.so_lines,
        "fg_stock": {"used_kg": _r3(g.fg_used), "items": g.fg_items},
        "sfg": {"name": g.sfg_name, "status": "rm_direct" if g.direct else g.sfg_status,
                "used_kg": _r3(g.sfg_used), "items": g.sfg_items},
        "to_make_kg": _r3(to_make),
        "bom": bom, "rm": g.rm, "issues": g.issues,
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

# Every catalogue row's type, to tell an item made in-house (fg / sfg) from a
# bought RM that happens to have a BOM.
_SKU_TYPES_SQL = "SELECT particulars, item_type FROM all_sku WHERE particulars IS NOT NULL"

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
    all_rows = pending_orders.pending_rows(lines, dispatches, plans, today, include_dispatched=False)
    rows = filter_rows(all_rows, company=company, so_type=so_type)
    # Internal SOs mark an item as made in-house whichever SO type is shown.
    internal_articles = {r.get("Description") for r in all_rows if is_internal(r.get("Customer Name"))}

    ids = [r["so_line_id"] for r in rows]
    line_types = {r["so_line_id"]: r["item_type"] for r in await conn.fetch(_LINE_TYPES_SQL, ids)}
    boms = await _fetch_boms(conn)
    names = {str(b["fg_sku_name"] or "").strip().lower() for b in boms}
    names |= {str(r.get("Description") or "").strip().lower() for r in rows}
    fg_uom = {r["name"]: float(r["uom"]) for r in await conn.fetch(_FG_UOM_SQL, sorted(names))}
    sfg_rows = await _fetch_sfg_rows(conn)
    stock = await latest_stock_service.fetch_item_totals(conn)
    po_lines = [dict(r) for r in await conn.fetch(_OPEN_PO_SQL, (company or "").strip().lower())]
    sku_types: dict[str, set] = defaultdict(set)
    for r in await conn.fetch(_SKU_TYPES_SQL):
        t = str(r["item_type"] or "").strip().lower()
        sku_types[normalise(r["particulars"])].update([t] if t else [])

    out = build_demand(rows, stock=stock or [], boms=boms, po_lines=po_lines,
                       sfg_rows=sfg_rows, line_types=line_types, fg_uom=fg_uom,
                       sku_types=dict(sku_types), internal_articles=internal_articles)
    if sfg_rows is None:
        out["notes"].append("The SFG map (sfg_canonical_map) is not on this database, "
                            "so no SFG stock was taken off.")
    if stock is None:
        out["notes"].append("Stock Take's tables are not on this database, so every stock figure is 0.")
    return out
