"""Floor requisitions — raise, list, issue, receive, cancel.

One row of floor_requisition (app/db/111_floor_requisition.sql) per request for
one article. Raised by the floor from the job card tab, issued by store, received
by the floor; cancelled while still raised.

A request can also be raised for a PROCESS ORDER LINE before its job card exists
(raise_for_plan_line, migration 154): a job card is not made while its material
is short, and the material still has to be asked for. attach_line_requests fills
in the job card once it is created, and from then on it is an ordinary request.

STOCK. Raising, receiving and cancelling touch no stock. ISSUING does: the kg
Stores issues is taken out of Stock Take at the factory's store
(_reduce_stock_on_issue), the mirror of what Material In adds there.

The browser sends only the job card, the article, the quantity and a note. The
place, the unit and the snapshot of what the floor was looking at are read from
the database here, so a request cannot claim a floor, unit or shortage the job
card does not have.

Every write must run inside the caller's transaction. Refusals are raised as
RequisitionError (the router turns them into HTTP errors); a place outside the
caller's grants raises place_scope's HTTPException directly.

STORES SEE THE WHOLE FACTORY (22 Dec 2026). A store user's floor grant is the
store's own floor ('Store', 'A185 Stores'…), never the floors that ask it for
material, so the floor limit would hide every request from them. A caller who may
ISSUE (production.floor_requisitions.issue; store_head) is therefore limited by
warehouse only when listing, issuing, cancelling and handling boxes
(serves_every_floor). Everyone else, and the floor's own Receive, keep the
warehouse + floor rule.
"""
from __future__ import annotations

from typing import Any, Optional

import logging

import asyncpg

from app.core.helpers import insert_with_pk_retry, new_short_time_id
from app.modules.floor_requisition import rules
from app.modules.stock_take import place_scope
from app.modules.stock_take.services import floor_stock_service
from app.modules.stock_take.services.transactions_service import _normalise_warehouse

log = logging.getLogger(__name__)

OPEN_INDEX = "uq_floor_requisition_open"
OPEN_LINE_INDEX = "uq_floor_requisition_open_line"
STATUSES = ("raised", "issued", "received", "cancelled")
MAX_PAGE_SIZE = 500
_TEXT_LIMIT = 500

#: The floor of a process order request raised before the article's first process
#: has a floor (or before it has any process). floor_requisition.floor is NOT
#: NULL, so it is stored as this, and attach_line_requests replaces it with the
#: job card's floor once the card is made (approving needs a floor on every step).
NO_FLOOR = "Floor not set"

# A process order line's first live job card: the one that carries its RM indent
# and is issued its material (production router _attach_line_requests).
_FIRST_CARD_SQL = (
    "SELECT job_card_id FROM job_card_v2 WHERE plan_line_id = $1 AND deleted_at IS NULL "
    "ORDER BY step_number, job_card_id LIMIT 1")

COLS = """requisition_id, job_card_id, warehouse, floor, material_sku_name, item_type,
          requested_qty, requested_unit, required_qty, required_unit,
          available_qty, available_unit, shortage_qty, shortage_unit,
          issued_qty, issued_unit, status, note, issue_note, cancel_reason,
          raised_by, raised_at, issued_by, issued_at, received_by, received_at,
          cancelled_by, cancelled_at, plan_line_id, plan_id, stock_txn_id"""

# What the store needs to know about the job card behind a request, read for the
# list only: a request row carries just the internal job_card_id. One read per
# page, not a JOIN, so the list's WHERE clause (floor, status, job_card_id are
# columns of both tables) stays unqualified and the count query untouched.
_JOB_CARD_KEYS = ("job_card_id", "job_card_number", "fg_sku_name", "customer_name", "batch_number",
                  "process_name", "stage", "status", "entity")
_JOB_CARDS_SQL = f"""
    SELECT {', '.join(_JOB_CARD_KEYS)}
      FROM job_card_v2
     WHERE job_card_id = ANY($1::bigint[])
"""

_QTY = ("requested_qty", "required_qty", "available_qty", "shortage_qty", "issued_qty")
_TS = ("raised_at", "issued_at", "received_at", "cancelled_at")

# The article's indent lines on this job card, RM before PM, in line order.
_INDENTS_SQL = """
    SELECT 'RM' AS item_type, material_sku_name, uom, gross_qty, reqd_qty, rm_indent_id AS line_id
      FROM job_card_rm_indent_v2
     WHERE job_card_id = $1 AND UPPER(BTRIM(material_sku_name)) = $2
    UNION ALL
    SELECT 'PM', material_sku_name, uom, gross_qty, reqd_qty, pm_indent_id
      FROM job_card_pm_indent_v2
     WHERE job_card_id = $1 AND UPPER(BTRIM(material_sku_name)) = $2
     ORDER BY item_type DESC, line_id
"""


class RequisitionError(Exception):
    """A refusal: the router answers HTTP `http_status` with {error, message, details}."""

    # The HTTP status is `http_status`, not `status`: a detail key named
    # `status` (the requisition's current status, on a 409) would otherwise
    # collide with it in **details.
    def __init__(self, http_status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = http_status
        self.error = error
        self.message = message
        self.details = details


def row_out(row) -> dict[str, Any]:
    out = dict(row)
    for k in _QTY:
        out[k] = float(out[k]) if out.get(k) is not None else None
    for k in _TS:
        out[k] = out[k].isoformat() if out.get(k) is not None else None
    return out


def _clean(text: Optional[str]) -> Optional[str]:
    t = (text or "").strip()
    return t[:_TEXT_LIMIT] or None


def _not_found(requisition_id: int) -> RequisitionError:
    return RequisitionError(404, "not_found", f"Requisition {requisition_id} does not exist.",
                            requisition_id=requisition_id)


def _qty_or_refuse(value: Any, unit: str) -> Any:
    try:
        return rules.parse_qty(value, unit)
    except rules.QtyError as exc:
        raise RequisitionError(400, "qty_invalid", str(exc), unit=unit) from None


def _is_open_clash(exc: asyncpg.UniqueViolationError) -> bool:
    name = getattr(exc, "constraint_name", None) or ""
    return name in (OPEN_INDEX, OPEN_LINE_INDEX) or OPEN_INDEX in str(exc)


async def raise_requisition(conn, user, *, job_card_id: int, material_sku_name: str,
                            requested_qty: Any, note: Optional[str]) -> dict[str, Any]:
    jc = await conn.fetchrow(
        "SELECT job_card_id, factory, floor, bom_id FROM job_card_v2 WHERE job_card_id = $1",
        job_card_id)
    if not jc:
        raise RequisitionError(404, "job_card_not_found", f"Job card {job_card_id} does not exist.",
                               job_card_id=job_card_id)
    warehouse = _normalise_warehouse(jc["factory"])
    floor = (jc["floor"] or "").strip()
    if not warehouse or not floor:
        raise RequisitionError(422, "job_card_has_no_place",
                               "This job card has no plant or floor, so material cannot be requested to it.",
                               job_card_id=job_card_id)
    place_scope.assert_place_allowed(user, warehouse, floor)

    key = rules.article_key(material_sku_name)
    from app.modules.production.services import jc_bom_changes
    # BOM changes (spec 2f): the plan-line lock first, then the article's live change.
    await jc_bom_changes.lock_line_for_card(conn, job_card_id)
    change = await jc_bom_changes.live_change_for(conn, job_card_id, material_sku_name) if key else None
    if change is not None and change["change_type"] == "removed":
        raise RequisitionError(422, "article_removed_from_job_card",
                               f"{(material_sku_name or '').strip()} was removed from this job card's BOM.",
                               material_sku_name=material_sku_name)
    bom = None
    indents: list = []
    if key:
        if jc["bom_id"] is not None:
            bom = await conn.fetchrow(
                "SELECT material_sku_name, item_type FROM bom_line "
                "WHERE bom_id = $1 AND UPPER(BTRIM(material_sku_name)) = $2 "
                "ORDER BY line_number LIMIT 1",
                jc["bom_id"], key)
        indents = list(await conn.fetch(_INDENTS_SQL, job_card_id, key))
    added = change if (change is not None and change["change_type"] == "added") else None
    if bom is None and not indents and added is None:
        raise RequisitionError(422, "article_not_on_job_card",
                               f"{(material_sku_name or '').strip()!r} is not on this job card's BOM or indents.",
                               material_sku_name=material_sku_name)

    if bom is None and not indents:
        # An article added to this job card (job_card_bom_change).
        article = added["material_sku_name"].strip()
        item_type = rules.article_key(added["item_type"]) or None
        unit = rules.unit_for(None, item_type)
        indent_lines = ([(unit, added["required_qty"], added["required_qty"])]
                        if added.get("required_qty") is not None else [])
    else:
        first = bom if bom is not None else indents[0]
        article = first["material_sku_name"].strip()
        item_type = rules.article_key(first["item_type"]) or None
        unit = rules.unit_for(indents[0]["uom"] if indents else None, item_type)
        indent_lines = [(line["uom"], line["gross_qty"], line["reqd_qty"]) for line in indents]
    qty = _qty_or_refuse(requested_qty, unit)

    stock = await floor_stock_service.fetch_floor_stock(conn, warehouse=warehouse, floor=floor)
    snap = rules.snapshot(
        unit=unit,
        indent_lines=indent_lines,
        stock=[s for s in stock["items"] if rules.article_key(s["item_name"]) == key],
    )
    actor = rules.actor_name(user)

    async def _insert():
        # A fresh number on EACH attempt, so a same-millisecond clash can retry.
        return await conn.fetchrow(
            f"""
            INSERT INTO floor_requisition (
                requisition_id, job_card_id, warehouse, floor, material_sku_name, item_type,
                requested_qty, requested_unit, required_qty, required_unit,
                available_qty, available_unit, shortage_qty, shortage_unit,
                note, raised_by
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
            RETURNING {COLS}
            """,
            new_short_time_id(), job_card_id, warehouse, floor, article, item_type,
            qty, unit,
            snap.required, unit if snap.required is not None else None,
            snap.available, unit,
            snap.shortage, unit if snap.shortage is not None else None,
            _clean(note), actor,
        )

    try:
        row = await insert_with_pk_retry(conn, _insert)
    except asyncpg.UniqueViolationError as exc:
        if not _is_open_clash(exc):
            raise
        open_id = await conn.fetchval(
            "SELECT requisition_id FROM floor_requisition "
            "WHERE job_card_id = $1 AND UPPER(BTRIM(material_sku_name)) = $2 AND status = 'raised'",
            job_card_id, key)
        raise RequisitionError(409, "open_requisition_exists",
                               f"Requisition {open_id} for this article is still waiting for store.",
                               requisition_id=open_id) from None
    return row_out(row)


async def raise_for_plan_line(conn, user, *, plan_line_id: int, material_sku_name: str,
                              requested_qty: Any, note: Optional[str]) -> dict[str, Any]:
    """Raise a request for a process order line (from the process order, not a job card).

    The place is the plan's factory and the floor of the line's FIRST process
    (where a job card's material is issued to). The article must be an RM or PM
    line of the line's BOM; its unit and what the line needs of it are read here,
    as raise_requisition reads them from the job card. The stock in the snapshot
    is that floor's, the figure the job card's Material allocation tab shows.

    NOT DEPENDENT ON FLOORS OR PROCESSES (24 Dec 2026). A line whose first
    process has no floor yet, or that has no process at all, is requested all the
    same: the floor is stored as NO_FLOOR, the snapshot counts no floor stock,
    and the job card's floor replaces it when the card is made.

    A line that already has job cards (an approved process order) gets the
    request on its first card straight away, as one raised from that card would
    be, so it shows on the card's Material allocation tab and the floor receives
    it there.

    The floor is not checked against the caller's Stock Take places: this is
    raised by a planner from the process order, who is granted factories, not
    counting floors. The route still requires floor_requisitions > create.
    """
    line = await conn.fetchrow(
        """
        SELECT l.plan_line_id, l.plan_id, l.bom_id, l.fg_sku_name,
               l.planned_qty_kg, l.planned_qty_units,
               p.warehouse, p.status AS plan_status,
               (SELECT btrim(s.floor) FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id ORDER BY s.step_order LIMIT 1) AS floor
          FROM production_plan_line_v2 l
          JOIN production_plan_v2 p ON p.plan_id = l.plan_id
         WHERE l.plan_line_id = $1
        """,
        plan_line_id)
    if not line:
        raise RequisitionError(404, "line_not_found", f"Process order line {plan_line_id} does not exist.",
                               plan_line_id=plan_line_id)
    if line["plan_status"] == "cancelled":
        raise RequisitionError(422, "plan_cancelled", "This process order is cancelled.",
                               plan_line_id=plan_line_id)
    warehouse = _normalise_warehouse(line["warehouse"])
    if not warehouse:
        raise RequisitionError(422, "line_has_no_place",
                               "This process order has no factory, so material cannot be requested for it.",
                               plan_line_id=plan_line_id)
    floor = (line["floor"] or "").strip() or None

    key = rules.article_key(material_sku_name)
    bom = None
    if key and line["bom_id"] is not None:
        bom = await conn.fetchrow(
            "SELECT material_sku_name, item_type, uom, quantity_per_unit, loss_pct FROM bom_line "
            "WHERE bom_id = $1 AND UPPER(BTRIM(material_sku_name)) = $2 "
            "AND lower(item_type) IN ('rm', 'pm') ORDER BY line_number LIMIT 1",
            line["bom_id"], key)
    if bom is None:
        raise RequisitionError(422, "article_not_on_bom",
                               f"{(material_sku_name or '').strip()!r} is not an RM or PM line of this article's BOM.",
                               material_sku_name=material_sku_name)
    article = bom["material_sku_name"].strip()
    item_type = rules.article_key(bom["item_type"]) or None
    unit = rules.unit_for(bom["uom"], item_type)
    qty = _qty_or_refuse(requested_qty, unit)

    # What the line needs of it: the indent its job card will carry.
    from app.modules.production.services.job_card_v2 import resolve_bom_multiplier
    multiplier, _, _ = await resolve_bom_multiplier(
        conn, fg_sku_name=line["fg_sku_name"],
        qty_kg=line["planned_qty_kg"], qty_units=line["planned_qty_units"])
    qpu = float(bom["quantity_per_unit"] or 0)
    loss = float(bom["loss_pct"] or 0)
    net = qpu * multiplier
    gross = net / (1 - loss / 100.0) if loss < 100 else net
    indent_lines = [(bom["uom"], round(gross, 3), round(net, 3))] if net > 0 else []

    # No floor yet: no floor stock to count, so nothing is available there.
    items = ((await floor_stock_service.fetch_floor_stock(conn, warehouse=warehouse, floor=floor))["items"]
             if floor else [])
    snap = rules.snapshot(
        unit=unit, indent_lines=indent_lines,
        stock=[s for s in items if rules.article_key(s["item_name"]) == key])
    floor = floor or NO_FLOOR
    actor = rules.actor_name(user)

    async def _insert():
        return await conn.fetchrow(
            f"""
            INSERT INTO floor_requisition (
                requisition_id, job_card_id, plan_line_id, plan_id,
                warehouse, floor, material_sku_name, item_type,
                requested_qty, requested_unit, required_qty, required_unit,
                available_qty, available_unit, shortage_qty, shortage_unit,
                note, raised_by
            ) VALUES ($1, NULL, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
            RETURNING {COLS}
            """,
            new_short_time_id(), line["plan_line_id"], line["plan_id"],
            warehouse, floor, article, item_type,
            qty, unit,
            snap.required, unit if snap.required is not None else None,
            snap.available, unit,
            snap.shortage, unit if snap.shortage is not None else None,
            _clean(note), actor,
        )

    try:
        row = await insert_with_pk_retry(conn, _insert)
    except asyncpg.UniqueViolationError as exc:
        if not _is_open_clash(exc):
            raise
        open_id = await conn.fetchval(
            "SELECT requisition_id FROM floor_requisition "
            "WHERE plan_line_id = $1 AND job_card_id IS NULL "
            "AND UPPER(BTRIM(material_sku_name)) = $2 AND status = 'raised'",
            plan_line_id, key)
        raise RequisitionError(409, "open_requisition_exists",
                               f"Requisition {open_id} for this article is still waiting for store.",
                               requisition_id=open_id) from None

    # The line already has job cards: the request goes onto the first one now.
    # If that card already has an open request for the article, it stays on the
    # line (attach_line_requests' rule) and is returned as raised.
    first_card = await conn.fetchval(_FIRST_CARD_SQL, plan_line_id)
    if first_card is not None:
        await attach_line_requests(conn, plan_line_id, rm_job_card_id=first_card)
        row = await conn.fetchrow(
            f"SELECT {COLS} FROM floor_requisition WHERE requisition_id = $1", row["requisition_id"])
    return row_out(row)


async def attach_line_requests(conn, plan_line_id: int, *, rm_job_card_id: Optional[int],
                               pm_job_card_id: Optional[int] = None) -> int:
    """Give a process order line's requests their job card, now that it exists.

    RM requests go to `rm_job_card_id` (the card that carries the line's RM
    indent), PM requests to `pm_job_card_id` (defaults to the same card). From
    then on a request is an ordinary job card request: it shows on the card's
    Material allocation tab, its boxes scan into the card, and the floor marks it
    received there. A request already received moves the card to
    material_received, as receiving it on the card would have.

    One at a time, each in a savepoint: two lines merged onto one process card
    can each hold an open request for the same article, and only one open request
    per job card + article is allowed. The second stays on its line (still
    visible to Stores), rather than failing the job card creation.

    A request raised before the line had a floor (NO_FLOOR) takes the job card's
    floor here, so that floor sees it and can receive it.
    """
    rows = await conn.fetch(
        "SELECT requisition_id, item_type, status FROM floor_requisition "
        "WHERE plan_line_id = $1 AND job_card_id IS NULL ORDER BY raised_at",
        plan_line_id)
    attached = 0
    received_on: set[int] = set()
    for r in rows:
        is_pm = rules.article_key(r["item_type"]) == "PM"
        target = (pm_job_card_id if is_pm else rm_job_card_id) or rm_job_card_id or pm_job_card_id
        if target is None:
            continue
        try:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE floor_requisition SET job_card_id = $2, "
                    "floor = CASE WHEN floor = $3 THEN COALESCE("
                    "(SELECT NULLIF(BTRIM(j.floor), '') FROM job_card_v2 j WHERE j.job_card_id = $2), "
                    "floor) ELSE floor END "
                    "WHERE requisition_id = $1 AND job_card_id IS NULL",
                    r["requisition_id"], target, NO_FLOOR)
        except asyncpg.UniqueViolationError:
            log.info("floor requisition %s stays on line %s: job card %s already has an open "
                     "request for the article", r["requisition_id"], plan_line_id, target)
            continue
        attached += 1
        if r["status"] == "received":
            received_on.add(target)
    if received_on:
        from app.modules.production.services.job_card_v2 import mark_material_received
        for jc in received_on:
            await mark_material_received(conn, jc)
    return attached


async def _reduce_stock_on_issue(conn, user, req: dict[str, Any]) -> dict[str, Any]:
    """Take what Stores just issued out of Stock Take. Never raises.

    A SUBTRACTION of the issued kg at the factory's store — W202 'Store', A185
    'A185 Stores', the places Material In posts its receipts to
    (purchase/services/stock_take_sync.stock_take_place) — under the request's
    article, Fresh Stock. It runs in a savepoint inside the issue's transaction:
    if the posting fails, the request is still issued and the reason is logged
    and returned, exactly as a Material In save survives a failed posting.

    NOT POSTED, and said so in the result:
      * a request in pieces — a ledger row needs a weight, and a count of pieces
        has none;
      * a warehouse with no store place in that map.

    The ledger stores units and kg both above zero; an issue is one movement, so
    units is 1.

    No group or sub-group is sent, and the request's item_type is the BOM's role
    (RM / PM), not the article's type: create_transaction takes all three from the
    article master, so the posting matches the stock line it comes off. Postings
    made before 29 Dec 2026 lacked them, and that blank group made the line's own
    + / - on the adjust screen fail validation.
    """
    from app.modules.purchase.services.stock_take_sync import place_label, stock_take_place
    from app.modules.stock_take.services import transactions_service

    rid = req["requisition_id"]
    if req.get("issued_unit") != rules.KG:
        return {"posted": False, "reason": "pieces",
                "message": "Issued in pieces: Stock Take was not reduced (a posting needs a weight)."}
    place = stock_take_place(req.get("warehouse"))
    if place is None:
        return {"posted": False, "reason": "no_store_place",
                "message": f"{req.get('warehouse')} has no store place in Stock Take, so it was not reduced."}
    warehouse, location = place
    target = (f"job card {req['job_card_id']}" if req.get("job_card_id")
              else f"process order {req.get('plan_id')}")
    try:
        async with conn.transaction():
            res = await transactions_service.create_transaction(
                conn,
                {"item_name": req["material_sku_name"],
                 "material_type": (req.get("item_type") or "").strip().upper(),
                 "stock_type": rules.FRESH, "units": 1, "qty_kg": req["issued_qty"],
                 "operation": "SUBTRACTION",
                 "reason": f"Issued on floor requisition {rid} to {req.get('floor')} for {target}"},
                warehouse=warehouse, location=location,
                created_by=rules.actor_name(user),
                created_by_user_id=getattr(user, "user_id", None),
            )
            txn = res["transaction"]
            await conn.execute(
                "UPDATE floor_requisition SET stock_txn_id = $2 WHERE requisition_id = $1",
                rid, txn["txn_id"])
    except Exception as exc:  # noqa: BLE001 - the issue must stand whatever the ledger does
        log.exception("floor requisition %s: Stock Take was not reduced on issue", rid)
        return {"posted": False, "reason": "error",
                "message": f"Stock Take was not reduced: {type(exc).__name__}: {exc}"}
    return {"posted": True, "txn_id": txn["txn_id"], "txn_code": txn.get("txn_code"),
            "place": place_label(warehouse, location), "qty_kg": float(req["issued_qty"]),
            "balance_after_kg": round(float(res["balance_after_kg"]), 3),
            "overdrawn": bool(res["overdrawn"])}


async def serves_every_floor(conn, user) -> bool:
    """Whether the caller is store: may issue requisitions, so is limited by
    warehouse only (see the module docstring). Asked only when it changes
    something, i.e. the caller has a floor grant."""
    if not place_scope.granted(user)[1]:
        return False
    from app.modules.auth.services.permission_service import check_permission
    role_ids = getattr(user, "role_ids", None) or [getattr(user, "role_id", None)]
    return await check_permission(conn, role_ids, bool(getattr(user, "is_admin", False)),
                                  "production", "floor_requisitions", None, "issue")


async def _load(conn, user, requisition_id: int, *, as_store: bool = False):
    """The request, refused (403) outside the caller's places. as_store: a store
    action (issue, cancel, boxes), where a store user's place is the whole warehouse."""
    row = await conn.fetchrow(f"SELECT {COLS} FROM floor_requisition WHERE requisition_id = $1",
                              requisition_id)
    if not row:
        raise _not_found(requisition_id)
    any_floor = as_store and await serves_every_floor(conn, user)
    place_scope.assert_place_allowed(user, row["warehouse"], row["floor"], any_floor=any_floor)
    return row


async def _transition(conn, requisition_id: int, from_status: str, set_sql: str,
                      *args: Any) -> dict[str, Any]:
    """One guarded UPDATE: it moves the row only if it is still in `from_status`,
    so two people acting at once cannot both win. set_sql's parameters start at $3."""
    row = await conn.fetchrow(
        f"UPDATE floor_requisition SET {set_sql} "
        f"WHERE requisition_id = $1 AND status = $2 RETURNING {COLS}",
        requisition_id, from_status, *args)
    if row:
        return row_out(row)
    current = await conn.fetchval("SELECT status FROM floor_requisition WHERE requisition_id = $1",
                                  requisition_id)
    if current is None:
        raise _not_found(requisition_id)
    raise RequisitionError(409, "status_changed",
                           f"Requisition {requisition_id} is already {current}. Reload to see it.",
                           requisition_id=requisition_id, status=current)


async def issue_requisition(conn, user, requisition_id: int, *, issued_qty: Any,
                            issue_note: Optional[str]) -> dict[str, Any]:
    row = await _load(conn, user, requisition_id, as_store=True)
    qty = _qty_or_refuse(issued_qty, row["requested_unit"])
    issued = await _transition(
        conn, requisition_id, "raised",
        "status = 'issued', issued_qty = $3, issued_unit = requested_unit, "
        "issue_note = $4, issued_by = $5, issued_at = now()",
        qty, _clean(issue_note), rules.actor_name(user))
    # Sent for consumption: the issued kg leaves Stock Take (never fails the issue).
    posting = await _reduce_stock_on_issue(conn, user, issued)
    issued["stock_txn_id"] = posting.get("txn_id")
    issued["stock_posting"] = posting
    return issued


async def receive_requisition(conn, user, requisition_id: int) -> dict[str, Any]:
    """The floor got what Stores issued. Its job card's material now counts as
    received (2026-12-17): START waits for that."""
    row = await _load(conn, user, requisition_id)
    result = await _transition(
        conn, requisition_id, "issued",
        "status = 'received', received_by = $3, received_at = now()",
        rules.actor_name(user))
    if row.get("job_card_id"):
        from app.modules.production.services.job_card_v2 import mark_material_received
        await mark_material_received(conn, row["job_card_id"])
    return result


async def cancel_requisition(conn, user, requisition_id: int, *,
                             reason: Optional[str]) -> dict[str, Any]:
    await _load(conn, user, requisition_id, as_store=True)
    why = _clean(reason)
    if not why:
        raise RequisitionError(400, "reason_required", "Give a reason for cancelling.",
                               requisition_id=requisition_id)
    return await _transition(
        conn, requisition_id, "raised",
        "status = 'cancelled', cancel_reason = $3, cancelled_by = $4, cancelled_at = now()",
        why, rules.actor_name(user))


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def list_requisitions(conn, user, *, status: Optional[str] = None,
                            warehouse: Optional[str] = None, floor: Optional[str] = None,
                            job_card_id: Optional[int] = None, search: Optional[str] = None,
                            plan_ids: Optional[list[int]] = None,
                            page: int = 1, page_size: int = 100) -> dict[str, Any]:
    """Newest raised first, only inside the caller's granted places (for store,
    its granted warehouses, every floor).

    plan_ids: the requests raised for those process orders' lines (whether or not
    they have since been given a job card). Not limited to the caller's Stock
    Take places: the process order page shows a planner the requests of their own
    process order."""
    where: list[str] = []
    args: list[Any] = []

    def add(sql: str, value: Any) -> None:
        args.append(value)
        where.append(sql.format(f"${len(args)}"))

    granted_w, granted_f = place_scope.granted(user)
    wanted_plans = sorted({int(p) for p in (plan_ids or []) if p is not None})
    if wanted_plans:
        add("plan_id = ANY({}::bigint[])", wanted_plans)
    else:
        if granted_f and await serves_every_floor(conn, user):
            granted_f = []      # store: every floor of its warehouses
        if granted_w:
            add("warehouse = ANY({})", granted_w)
        if granted_f:
            add("UPPER(floor) = ANY({})", granted_f)
    if status:
        add("status = {}", status)
    if warehouse and warehouse.strip():
        add("warehouse = {}", _normalise_warehouse(warehouse))
    if floor and floor.strip():
        add("UPPER(floor) = {}", floor.strip().upper())
    if job_card_id is not None:
        add("job_card_id = {}", job_card_id)
    for word in (search or "").upper().split():
        add("UPPER(material_sku_name) LIKE {}", _like(word))

    clause = f" WHERE {' AND '.join(where)}" if where else ""
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), MAX_PAGE_SIZE)
    total = await conn.fetchval(f"SELECT COUNT(*) FROM floor_requisition{clause}", *args)
    rows = await conn.fetch(
        f"SELECT {COLS} FROM floor_requisition{clause} "
        f"ORDER BY raised_at DESC, requisition_id DESC "
        f"LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}",
        *args, page_size, (page - 1) * page_size)
    cards = await job_cards_by_id(conn, [r["job_card_id"] for r in rows])
    responses = await store_responses_by_id(conn, [r["requisition_id"] for r in rows])
    orders = await process_orders_by_line(conn, [r["plan_line_id"] for r in rows])
    items = [{**row_out(r), "job_card": cards.get(r["job_card_id"]),
              # What a request with no job card yet is for (None for the rest).
              "process_order": orders.get(r["plan_line_id"]),
              "store_response": responses.get(r["requisition_id"])} for r in rows]
    return {"items": items, "total": int(total or 0), "page": page, "page_size": page_size}


async def process_orders_by_line(conn, line_ids: list) -> dict[int, dict[str, Any]]:
    """plan_line_id -> {plan_id, plan_line_id, fg_sku_name, customer_name}, for the
    requests raised for a process order line. A line since deleted is simply absent."""
    wanted = sorted({int(i) for i in line_ids if i is not None})
    if not wanted:
        return {}
    rows = await conn.fetch(
        "SELECT plan_line_id, plan_id, fg_sku_name, customer_name "
        "FROM production_plan_line_v2 WHERE plan_line_id = ANY($1::bigint[])", wanted)
    return {r["plan_line_id"]: dict(r) for r in rows}


async def has_store_response_columns(conn) -> bool:
    """Whether migration 112 has run. Checked instead of assumed, so the backend can
    deploy before the migration without the list breaking."""
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = 'floor_requisition' AND column_name = 'store_response')"))


async def store_responses_by_id(conn, ids: list[int]) -> dict[int, dict[str, Any]]:
    """requisition_id -> store's latest WhatsApp reply {response, by, at}, for the
    requests that have one. Empty when migration 112 has not run."""
    wanted = sorted({int(i) for i in ids if i is not None})
    if not wanted or not await has_store_response_columns(conn):
        return {}
    rows = await conn.fetch(
        "SELECT requisition_id, store_response, store_response_by, store_response_at "
        "FROM floor_requisition WHERE requisition_id = ANY($1::bigint[]) AND store_response IS NOT NULL",
        wanted)
    return {r["requisition_id"]: {"response": r["store_response"], "by": r["store_response_by"],
                                  "at": r["store_response_at"].isoformat() if r["store_response_at"] else None}
            for r in rows}


async def job_cards_by_id(conn, ids: list[int]) -> dict[int, dict[str, Any]]:
    """job_card_id -> the job card's number, product, customer, batch and stage.

    A request's job card cannot be deleted (ON DELETE RESTRICT), but a soft-deleted
    or cancelled one still reads here: the request is history and names what it was
    for. Only ids on the page are read, sorted so the statement is stable."""
    wanted = sorted({int(i) for i in ids if i is not None})
    if not wanted:
        return {}
    rows = await conn.fetch(_JOB_CARDS_SQL, wanted)
    return {r["job_card_id"]: {k: r[k] for k in _JOB_CARD_KEYS} for r in rows}
