"""Material In -> Stock Take: a PO's received boxes go into Stock Take when Save stores them.

Saving the boxes is the main job. PUT and POST /{txn}/boxes (the two requests one
Material In Save makes) store and commit the boxes first, then call sync_after_save,
which brings Stock Take up to date for the PO. It runs in a transaction of its own and
never raises, so a Stock Take failure never fails or undoes the box save. The next Save
posts whatever is still missing.

ONE ENTRY PER ITEM, NOT PER BOX. The boxes still to post are grouped by item and place
into one ADDITION (units = boxes, qty_kg = their total), and one SUBTRACTION when boxes
already posted have changed or gone. A Stock Take posting is final (the ledger blocks
UPDATE and DELETE), so a changed box is posted as "take out what went in, add what is
there now", never as an edit.

WHAT IS ALREADY IN STOCK TAKE. po_box_stock_take (migration 147) holds, per posted box,
what it was posted as. Comparing that with the PO's boxes now gives the difference. Only
boxes created after po_stock_take_start.started_at are posted: older boxes were received
before this existed and are in Stock Take through the floor counts. Boxes copied from
IMS (client_key 'ims:...') never are; their stock came in with the stock take.

WHERE IT GOES. The PO's warehouse, as stock_take_place maps it. W202 and A185 receive
into their store floor; every other place is posted directly, under the place names the
cold storage report already loads into.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from app.core.sites import canonical_site, site_kind
from app.modules.stock_take import floors
from app.modules.stock_take.services import transactions_service

log = logging.getLogger(__name__)

STOCK_TYPE = "Fresh Stock"

#: Stock Take (warehouse, floor) for the sites that need more than their own name.
#: W202 and A185 receive into their stores; the cold stores go where the cold
#: storage report loads them (scripts/gen_cold_storage_load.py PLACES), so a count
#: from the report and a posting from Material In land on the same place.
_PLACES: dict[str, tuple[str, str]] = {
    "W202": ("W202", "Store"),
    "A185": ("A185", "A185 Stores"),
    # PM receives onto the floor the Tally PM load (entry_id PM1222) counted.
    "Packing Material": ("PACKING MATERIAL", "PM Store"),
    "Savla D-39": ("D39", "Savla"),
    "Savla D-514": ("D514", "Savla"),
    "Savla Bond": ("D514", "Savla Bond"),
    "Rishi": ("RISHI", "Rishi"),
    "Eskimo": ("ESKIMO", "Eskimo"),
    "PM Cold Storage": ("PM COLD", "PM Cold"),
    "Sheetal Cold": ("SHEETAL COLD", "Sheetal Cold"),
}

#: The legacy cold "From" of IMS: not one store, so there is nowhere to post to.
_NOT_A_PLACE = frozenset({"Cold Storage"})


def stock_take_place(warehouse: Optional[str]) -> Optional[tuple[str, str]]:
    """The Stock Take (warehouse, floor) a PO booked to `warehouse` receives into.

    Any spelling of a site counts as that site ('W-202', 'D-39'). A warehouse or cold
    store without a mapping is its own place: (its name upper-cased without hyphens,
    its name). None for a blank, unknown or legacy name: nothing can be posted."""
    if not (warehouse or "").strip():
        return None
    name = canonical_site(warehouse)
    if name in _PLACES:
        return _PLACES[name]
    if name in _NOT_A_PLACE or site_kind(warehouse) not in ("warehouse", "cold"):
        return None
    return floors.normalise_warehouse(name), name


def place_label(warehouse: str, location: str) -> str:
    """'W202 · Store', 'Savla D-39 · Savla'; a place whose floor is its own name is
    shown once ('F53', 'Rishi')."""
    label = floors.warehouse_label(warehouse)
    if location.strip().upper() in (label.upper(), floors.normalise_warehouse(warehouse)):
        return location.strip()
    return f"{label} · {location.strip()}"


@dataclass(frozen=True)
class BoxState:
    """What one box is (or was posted as) in Stock Take.

    Two states are the same box in Stock Take when item, place and kg agree. The type,
    group and sub-group only label the entry: a PO re-upload that re-matches a line to
    another group moves no stock, so it must not post anything."""
    item_name: str
    material_type: str = field(compare=False)
    item_category: str = field(compare=False)
    item_subcategory: str = field(compare=False)
    warehouse: str = ""
    location: str = ""
    qty_kg: Decimal = Decimal("0")


@dataclass
class Posting:
    """One Stock Take ledger entry: boxes of one item at one place, one direction."""
    operation: str
    item_name: str
    material_type: str
    item_category: str
    item_subcategory: str
    warehouse: str
    location: str
    units: int = 0
    qty_kg: Decimal = Decimal("0")
    box_ids: list[str] = field(default_factory=list)


def plan_postings(want: dict[str, BoxState], have: dict[str, BoxState]) -> list[Posting]:
    """The entries that turn `have` (posted, by box id) into `want` (the boxes now).

    A new box is added, a box gone is taken out, and a box that changed in any way is
    taken out as it was and added as it is. Grouped by direction, item and place:
    subtractions first, then additions, each sorted by item, warehouse and floor."""
    groups: dict[tuple, Posting] = {}

    def put(op: str, box_id: str, s: BoxState) -> None:
        key = (op, s.item_name, s.warehouse, s.location)
        p = groups.get(key)
        if p is None:
            p = groups[key] = Posting(op, s.item_name, s.material_type, s.item_category,
                                      s.item_subcategory, s.warehouse, s.location)
        p.units += 1
        p.qty_kg += s.qty_kg
        p.box_ids.append(box_id)

    for box_id in sorted(set(want) | set(have)):
        now, was = want.get(box_id), have.get(box_id)
        if now == was:
            continue
        if was is not None:
            put("SUBTRACTION", box_id, was)
        if now is not None:
            put("ADDITION", box_id, now)

    order = {"SUBTRACTION": 0, "ADDITION": 1}
    return sorted(groups.values(),
                  key=lambda p: (order[p.operation], p.item_name, p.warehouse, p.location))


# ── The database half ────────────────────────────────────────────────────────

#: Two requests of one Save (PUT and POST /boxes) can both get here at once. Each sync
#: of a PO waits for the one before it, so the second sees what the first posted and
#: posts only the rest. Not the boxes' own lock (receipt_match.BOX_LOCK_SQL): a sync
#: must never hold up a box save.
_SYNC_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('po_stock_take:' || $1))"

_SET_UP_SQL = ("SELECT to_regclass('po_box_stock_take') IS NOT NULL "
               "AND to_regclass('po_stock_take_start') IS NOT NULL")

#: The PO's boxes that belong in Stock Take: weighed, saved since go-live, not IMS copies.
#: The item is the PO line's article name as the PO book spells it, upper-cased as Stock
#: Take keys articles; its type, group and sub-group are the line's catalogue match.
_WANT_SQL = """
    SELECT b.box_id, b.net_weight,
           UPPER(BTRIM(COALESCE(NULLIF(BTRIM(l.sku_name), ''), l.particulars, ''))) AS item_name,
           COALESCE(l.item_type, '')     AS material_type,
           COALESCE(l.item_category, '') AS item_category,
           COALESCE(l.sub_category, '')  AS item_subcategory
      FROM po_box b
      LEFT JOIN po_line l ON l.transaction_no = b.transaction_no AND l.line_number = b.line_number
     WHERE b.transaction_no = $1
       AND b.net_weight > 0
       AND b.created_at >= (SELECT started_at FROM po_stock_take_start)
       AND COALESCE(b.client_key, '') NOT LIKE 'ims:%'
"""

_HAVE_SQL = """
    SELECT box_id, item_name, material_type, item_category, item_subcategory,
           warehouse, location, qty_kg
      FROM po_box_stock_take WHERE transaction_no = $1
"""

_UPSERT_SQL = """
    INSERT INTO po_box_stock_take
        (box_id, transaction_no, item_name, material_type, item_category, item_subcategory,
         warehouse, location, qty_kg, txn_id, updated_at)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, now())
    ON CONFLICT (box_id) DO UPDATE SET
        transaction_no = EXCLUDED.transaction_no, item_name = EXCLUDED.item_name,
        material_type = EXCLUDED.material_type, item_category = EXCLUDED.item_category,
        item_subcategory = EXCLUDED.item_subcategory, warehouse = EXCLUDED.warehouse,
        location = EXCLUDED.location, qty_kg = EXCLUDED.qty_kg, txn_id = EXCLUDED.txn_id,
        updated_at = now()
"""


def _state(row, warehouse: str, location: str, qty_kg) -> BoxState:
    return BoxState(item_name=row["item_name"], material_type=row["material_type"],
                    item_category=row["item_category"], item_subcategory=row["item_subcategory"],
                    warehouse=warehouse, location=location,
                    # Numeric(15,3) both sides, so 9.5 and 9.500 compare equal.
                    qty_kg=Decimal(qty_kg).quantize(Decimal("0.001")))


async def sync_po(conn, transaction_no: str, *, actor: str, actor_user_id: Optional[int]) -> dict[str, Any]:
    """Post to Stock Take whatever of this PO's boxes is not in it as it is now.

    Returns {"postings": [...]} (empty when nothing changed), or {"skipped": reason}:
    'not_set_up' (migration 147 not applied), 'no_warehouse' / 'unknown_warehouse'
    (boxes to post but nowhere to post them). Raises on a database or ledger error,
    with nothing posted: everything here is one transaction."""
    if not await conn.fetchval(_SET_UP_SQL):
        return {"skipped": "not_set_up"}
    async with conn.transaction():
        await conn.execute(_SYNC_LOCK_SQL, transaction_no)
        header = await conn.fetchrow(
            "SELECT warehouse, po_number FROM po_header WHERE transaction_no = $1", transaction_no)
        if header is None:
            return {"postings": []}
        want_rows = [r for r in await conn.fetch(_WANT_SQL, transaction_no) if r["item_name"]]
        have = {r["box_id"]: _state(r, r["warehouse"], r["location"], r["qty_kg"])
                for r in await conn.fetch(_HAVE_SQL, transaction_no)}
        place = stock_take_place(header["warehouse"])
        if place is None:
            if not want_rows and not have:
                return {"postings": []}
            if not (header["warehouse"] or "").strip():
                return {"skipped": "no_warehouse"}
            return {"skipped": "unknown_warehouse", "warehouse": header["warehouse"]}
        warehouse, location = place
        want = {r["box_id"]: _state(r, warehouse, location, r["net_weight"]) for r in want_rows}

        reason = f"Material In {header['po_number'] or transaction_no}"
        added_by: dict[str, int] = {}
        out = []
        for p in plan_postings(want, have):
            res = await transactions_service.create_transaction(
                conn,
                {"item_name": p.item_name, "material_type": p.material_type,
                 "item_category": p.item_category, "item_subcategory": p.item_subcategory,
                 "stock_type": STOCK_TYPE, "units": p.units, "qty_kg": p.qty_kg,
                 "operation": p.operation, "reason": reason},
                warehouse=p.warehouse, location=p.location,
                created_by=actor, created_by_user_id=actor_user_id,
            )
            txn = res["transaction"]
            if p.operation == "ADDITION":
                added_by.update(dict.fromkeys(p.box_ids, txn["txn_id"]))
            out.append({"operation": p.operation, "item_name": p.item_name,
                        "place": place_label(p.warehouse, p.location), "units": p.units,
                        "qty_kg": float(p.qty_kg), "txn_code": txn.get("txn_code")})

        gone = [b for b in have if b not in want]
        if gone:
            await conn.execute("DELETE FROM po_box_stock_take WHERE box_id = ANY($1::text[])", gone)
        if added_by:
            await conn.executemany(_UPSERT_SQL, [
                (b, transaction_no, s.item_name, s.material_type, s.item_category, s.item_subcategory,
                 s.warehouse, s.location, s.qty_kg, added_by[b])
                for b, s in want.items() if b in added_by
            ])
        return {"postings": out}


def _actor(user) -> str:
    """created_by for the ledger, as Stock Take's own posting endpoint names a user."""
    return (getattr(user, "full_name", None) or getattr(user, "email", None)
            or getattr(user, "phone", None) or f"user:{getattr(user, 'user_id', '?')}")


async def sync_after_save(pool, transaction_no: str, user) -> dict[str, Any]:
    """sync_po for a box save that has committed. Never raises: the boxes are saved
    whatever happens here, and the next Save posts what this one could not."""
    try:
        async with pool.acquire() as conn:
            return await sync_po(conn, transaction_no, actor=_actor(user),
                                 actor_user_id=getattr(user, "user_id", None))
    except Exception as exc:  # noqa: BLE001 -- the box save must not fail on Stock Take
        log.exception("Material In -> Stock Take failed for %s", transaction_no)
        return {"error": str(exc) or exc.__class__.__name__}
