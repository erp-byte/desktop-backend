"""Process orders made against a projection, and Link SO.

A projection (app/modules/projections, migration 166) is what a customer is
expected to buy: customer, article, kg, value. SO Creation can make a process
order against one before the customer's SO exists (design:
docs/superpowers/specs/2026-12-30-projection-process-orders-design.md):

* the order is an ordinary process order whose line carries `projection_id`
  and no SO rows (migration 167). Its kg comes off the projection: a
  projection's ordered kg is the planned kg of its lines whose plan isn't
  cancelled, and no more than the projection's kg can be ordered;
* while the line has no SO it is "waiting": its job cards print no box QR
  labels or carton stickers, and its Packing card neither opens batches nor
  takes boxes (waiting_refusal_for_card);
* Link SO moves the line's kg onto real SO rows, filling the ticked rows in
  turn, each up to what it has pending. What doesn't fit stays unlinked, to
  link later. What the line holds on each row is recorded in
  plan_line_so_link: a normal line holds its whole qty on its SO rows and
  nothing records it per line (so_reservation), but a projection line can be
  partly linked;
* a qty change on a projection line moves only what it has linked, and never
  the customer's SO quantity (so_reservation hands projection lines here);
* a projection order is never folded into another line's chain.

Every write must run inside the caller's transaction.
"""
from __future__ import annotations

import logging
from typing import Any

from app.modules.production.services import so_reservation

logger = logging.getLogger(__name__)

_STEP = 0.0005  # below one NUMERIC(12,3) step

WAIT_MESSAGE = ("This order was made against a projection. Link it to an SO on SO Creation "
                "before printing stickers.")
# The Packing card's refusals (START, Open Batch, scanning boxes in).
PACKING_WAIT_MESSAGE = ("This order was made against a projection. Link it to an SO on SO Creation "
                        "before packing starts.")


# ── Is migration 167 there? ───────────────────────────────────────────────

# Migration 167 adds production_plan_line_v2.projection_id and plan_line_so_link.
# It runs at startup, and a failure there (a missed lock, an earlier migration
# failing) doesn't stop the server. A read of the missing column can't be
# caught mid-request (Postgres aborts the whole transaction), so the server
# checks once at startup (probe_schema, from main.py) and, without 167, the
# shared production paths (plan create, job cards, qty edits, reservations)
# use their pre-167 SQL and only projection orders are off. True until checked,
# so code that never starts the app behaves as with 167 applied.
_schema_ready = True

_SCHEMA_SQL = """
SELECT to_regclass('public.plan_line_so_link') IS NOT NULL
   AND EXISTS (SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass('public.production_plan_line_v2')
                  AND attname = 'projection_id'
                  AND NOT attisdropped)
"""

MISSING_167_MESSAGE = ("Process orders against a projection are off: the server is missing "
                       "migration 167. Restart the backend and check its log.")


def schema_ready() -> bool:
    """Whether migration 167 was found at startup."""
    return _schema_ready


async def probe_schema(conn) -> bool:
    """Look for migration 167 in the catalog and remember the answer. A failed
    look keeps the answer it had."""
    global _schema_ready
    try:
        ready = bool(await conn.fetchval(_SCHEMA_SQL))
    except Exception:
        logger.exception("Could not check for migration 167; keeping schema_ready=%s", _schema_ready)
        return _schema_ready
    _schema_ready = ready
    if not ready:
        logger.error("Migration 167 (projection process orders) is not applied: production runs "
                     "without it and process orders against a projection are refused.")
    return ready


def projection_id_sql(alias: str | None = None) -> str:
    """The plan line's projection_id for a SELECT list (NULL before 167)."""
    if not _schema_ready:
        return "NULL::bigint AS projection_id"
    return f"{alias}.projection_id" if alias else "projection_id"


def line_wait_sql(alias: str = "l") -> str:
    """SELECT-list columns projection_id and waiting_for_so (made against a
    projection, no SO linked yet) for plan line `alias`."""
    if not _schema_ready:
        return "NULL::bigint AS projection_id, FALSE AS waiting_for_so"
    return (f"{alias}.projection_id, ({alias}.projection_id IS NOT NULL AND NOT EXISTS "
            f"(SELECT 1 FROM plan_line_so_link k WHERE k.plan_line_id = {alias}.plan_line_id))"
            f" AS waiting_for_so")


class ProjectionOverOrder(so_reservation.OverAllocation):
    """More kg than the projection has left to order."""


class ProjectionRefusal(Exception):
    """A refusal the router answers with HTTP `status` and as_detail()."""

    def __init__(self, status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.details = details

    def as_detail(self) -> dict:
        return {"error": self.error, "message": self.message, **self.details}


def _f(v) -> float:
    return float(v or 0)


def split_link(unlinked_kg, unlinked_units, rows: list) -> list[tuple[int, float, float]]:
    """What each ticked SO row takes of a line's unlinked kg and pcs.

    `rows` = [(so_fulfillment_id, pending_kg, pending_units)] in the order the
    user ticked them; pending_units None = no limit (a row with no ordered pcs).
    Kg fills each row up to its pending kg, in turn; pcs go with the kg in
    proportion, each capped at the row's pending pcs, and the part that takes
    the last of the kg takes the pcs left. Rows that would take nothing are
    left out. Returns [(so_fulfillment_id, kg, pcs)]."""
    total_kg = round(max(0.0, _f(unlinked_kg)), 3)
    total_u = round(max(0.0, _f(unlinked_units)), 3)
    left_kg, left_u = total_kg, total_u
    out: list[tuple[int, float, float]] = []
    for fid, pend_kg, pend_u in rows:
        if left_kg < _STEP:
            break
        k = round(min(left_kg, max(0.0, _f(pend_kg))), 3)
        if k < _STEP:
            continue
        last = round(left_kg - k, 3) < _STEP
        u = left_u if last else round(total_u * k / total_kg, 3)
        u = min(u, left_u)
        if pend_u is not None:
            u = min(u, max(0.0, round(float(pend_u), 3)))
        u = round(max(0.0, u), 3)
        out.append((int(fid), k, u))
        left_kg = round(left_kg - k, 3)
        left_u = round(left_u - u, 3)
    return out


def trim_links(links: dict, *, new_kg, new_units) -> dict[int, tuple[float, float]]:
    """What each link row gives back so the links fit the line's new qty.

    `links` = {so_fulfillment_id: (kg, pcs)} the line holds. Only what goes
    below the linked total comes off (a cut comes off the unlinked part first),
    in proportion to what each row holds; kg and pcs apart. Returns
    {so_fulfillment_id: (kg, pcs)} to give back."""
    linked_kg = sum(_f(k) for k, _ in links.values())
    linked_u = sum(_f(u) for _, u in links.values())
    by_kg = so_reservation.split_release(max(0.0, linked_kg - _f(new_kg)),
                                         {f: _f(k) for f, (k, _) in links.items()})
    by_u = so_reservation.split_release(max(0.0, linked_u - _f(new_units)),
                                        {f: _f(u) for f, (_, u) in links.items()})
    return {f: (by_kg.get(f, 0.0), by_u.get(f, 0.0))
            for f in links if f in by_kg or f in by_u}


def _norm(s) -> str:
    return " ".join(str(s or "").split()).lower()


def _kg(v) -> str:
    return f"{round(_f(v), 3):g}"


# ── Reading a line / a projection ─────────────────────────────────────────

# The projection row, locked. What its live lines have ordered is read by
# _ORDERED_SQL in a LATER statement: under READ COMMITTED a statement that
# waits on the lock still reads from the snapshot it started with, so a sum
# taken in the locking statement would miss lines another planner committed
# while it waited, and both could order the same kg.
_PROJECTION_SQL = """
SELECT p.projection_id, p.customer_name, p.article_name, p.quantity_kg, p.deleted_at
  FROM projection p
 WHERE p.projection_id = $1
   FOR UPDATE OF p
"""

# What the projection's live lines (plan not cancelled) have ordered, leaving
# out line $2 (NULL on create).
_ORDERED_SQL = """
SELECT COALESCE(SUM(l.planned_qty_kg), 0)
  FROM production_plan_line_v2 l
  JOIN production_plan_v2 pp ON pp.plan_id = l.plan_id
 WHERE l.projection_id = $1
   AND pp.status <> 'cancelled'
   AND l.plan_line_id IS DISTINCT FROM $2::bigint
"""


async def _locked_projection(conn, projection_id, other_than_line=None) -> dict | None:
    """The projection locked FOR UPDATE, with `ordered_kg` = what its other live
    lines have ordered, counted after the lock is held. None when not found."""
    row = await conn.fetchrow(_PROJECTION_SQL, projection_id)
    if row is None:
        return None
    ordered = await conn.fetchval(_ORDERED_SQL, projection_id, other_than_line)
    return {**dict(row), "ordered_kg": ordered or 0}


async def projection_of_line(conn, plan_line_id) -> int | None:
    """The projection a plan line was made against, or None (an SO line)."""
    if plan_line_id is None or not _schema_ready:
        return None
    return await conn.fetchval(
        "SELECT projection_id FROM production_plan_line_v2 WHERE plan_line_id = $1",
        plan_line_id,
    )


def _projection_error(pid, message: str) -> dict:
    return {"error": "projection_line", "message": message, "projection_id": pid}


async def check_new_line(conn, line: dict) -> dict | None:
    """A plan line about to be made against a projection: None when it may be,
    else the {"error": "projection_line", "message"} envelope create_plan
    returns (the router answers 400 and rolls the create back). Lines without
    a projection_id pass untouched."""
    raw = line.get("projection_id")
    if raw in (None, ""):
        return None
    if not _schema_ready:
        return _projection_error(raw, MISSING_167_MESSAGE)
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return _projection_error(raw, f"Projection {raw!r} is not a projection number.")
    if line.get("linked_so_fulfillment_ids"):
        return _projection_error(pid, "A process order line is made against a projection or "
                                      "against SOs, not both.")
    row = await _locked_projection(conn, pid)
    if row is None or row["deleted_at"] is not None:
        return _projection_error(pid, f"Projection {pid} was not found. It may have been deleted.")
    if _norm(row["article_name"]) != _norm(line.get("fg_sku_name")):
        return _projection_error(pid, (f"Projection {pid} is for {row['article_name']}, not "
                                       f"{line.get('fg_sku_name')}."))
    left = round(_f(row["quantity_kg"]) - _f(row["ordered_kg"]), 3)
    kg = round(_f(line.get("planned_qty_kg")), 3)
    if kg > left + _STEP:
        return _projection_error(pid, (f"Projection {pid} has {_kg(max(left, 0))} kg left to order; "
                                       f"{_kg(kg)} kg was asked for."))
    return None


# ── The wait: stickers and the Packing card ───────────────────────────────

async def waiting_for_line(conn, plan_line_id) -> int | None:
    """The projection id while the line is waiting for an SO (made against a
    projection, nothing linked yet), else None."""
    if plan_line_id is None or not _schema_ready:
        return None
    return await conn.fetchval(
        """
        SELECT l.projection_id
          FROM production_plan_line_v2 l
         WHERE l.plan_line_id = $1
           AND l.projection_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM plan_line_so_link k WHERE k.plan_line_id = l.plan_line_id)
        """,
        plan_line_id,
    )


async def waiting_refusal_for_card(conn, job_card_id, *, packing_only: bool = False) -> dict | None:
    """The 409 detail for a sticker / Packing action on a card whose order is
    still waiting for an SO, else None. packing_only: refuse only on the
    Packing card (output FG) — starting it, opening a batch or scanning boxes
    in — with PACKING_WAIT_MESSAGE."""
    if not _schema_ready:
        return None
    row = await conn.fetchrow(
        """
        SELECT l.projection_id, upper(COALESCE(j.output_kind, '')) AS output_kind
          FROM job_card_v2 j
          JOIN production_plan_line_v2 l ON l.plan_line_id = j.plan_line_id
         WHERE j.job_card_id = $1
           AND l.projection_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM plan_line_so_link k WHERE k.plan_line_id = l.plan_line_id)
        """,
        job_card_id,
    )
    if row is None:
        return None
    if packing_only and row["output_kind"] != "FG":
        return None
    return {"error": "projection_not_linked",
            "message": PACKING_WAIT_MESSAGE if packing_only else WAIT_MESSAGE,
            "projection_id": row["projection_id"]}


# ── Link SO ───────────────────────────────────────────────────────────────

async def _links(conn, plan_line_id) -> dict[int, tuple[float, float]]:
    rows = await conn.fetch(
        "SELECT so_fulfillment_id, qty_kg, qty_units FROM plan_line_so_link WHERE plan_line_id = $1",
        plan_line_id,
    )
    return {int(r["so_fulfillment_id"]): (_f(r["qty_kg"]), _f(r["qty_units"])) for r in rows}


async def _customers(conn, fids: list[int]) -> str | None:
    """The linked SOs' customers, distinct, in link order, joined ", " (as the
    same-article merge joins them)."""
    if not fids:
        return None
    rows = await conn.fetch(
        "SELECT so_fulfillment_id, customer_name FROM so_fulfillment_v2 "
        "WHERE so_fulfillment_id = ANY($1::bigint[])",
        fids,
    )
    by_id = {int(r["so_fulfillment_id"]): (r["customer_name"] or "").strip() for r in rows}
    seen, out = set(), []
    for f in fids:
        c = by_id.get(f) or ""
        if c and c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return ", ".join(out) or None


async def link_so(conn, plan_line_id: int, fids, *, actor: str | None,
                  actor_user_id: int | None) -> dict:
    """Move a projection line's unlinked kg onto the ticked SO rows, filling
    them in the order given, each up to its pending kg (split_link). What
    doesn't fit stays unlinked. Raises ProjectionRefusal; writes nothing then."""
    fids = list(dict.fromkeys(int(f) for f in (fids or []) if f is not None))
    if not fids:
        raise ProjectionRefusal(400, "no_rows", "Tick at least one SO to link.")

    line = await conn.fetchrow(
        """
        SELECT l.plan_line_id, l.plan_id, l.projection_id, l.fg_sku_name,
               l.planned_qty_kg, l.planned_qty_units, l.linked_so_fulfillment_ids,
               p.status AS plan_status, p.entity
          FROM production_plan_line_v2 l
          JOIN production_plan_v2 p ON p.plan_id = l.plan_id
         WHERE l.plan_line_id = $1
           FOR UPDATE OF l, p
        """,
        plan_line_id,
    )
    if line is None:
        raise ProjectionRefusal(404, "line_not_found", f"Process order line {plan_line_id} was not found.")
    pid = line["projection_id"]
    if pid is None:
        raise ProjectionRefusal(409, "not_a_projection_line",
                                "This process order was made for an SO, not a projection; "
                                "there is nothing to link.")
    if line["plan_status"] == "cancelled":
        raise ProjectionRefusal(409, "plan_cancelled",
                                f"Process order {line['plan_id']} is cancelled; it can't be linked.")

    links = await _links(conn, plan_line_id)
    unlinked_kg = round(_f(line["planned_qty_kg"]) - sum(k for k, _ in links.values()), 3)
    unlinked_u = round(_f(line["planned_qty_units"]) - sum(u for _, u in links.values()), 3)
    if unlinked_kg < _STEP:
        raise ProjectionRefusal(409, "nothing_to_link", "All of this order's kg is already linked to SOs.")

    rows = await conn.fetch(
        """
        SELECT sf.so_fulfillment_id AS fid, sf.entity, sf.fg_sku_name, sf.customer_name,
               sf.pending_qty_kg, sf.pending_qty_units, sf.order_status, h.so_number
          FROM so_fulfillment_v2 sf
          LEFT JOIN so_line   sl ON sl.so_line_id = sf.so_line_id
          LEFT JOIN so_header h  ON h.so_id       = sl.so_id
         WHERE sf.so_fulfillment_id = ANY($1::bigint[])
           FOR UPDATE OF sf
        """,
        fids,
    )
    by_id = {int(r["fid"]): r for r in rows}
    entity, article = _norm(line["entity"]), _norm(line["fg_sku_name"])
    wrong = [f for f in fids
             if f not in by_id
             or _norm(by_id[f]["entity"]) != entity
             or _norm(by_id[f]["fg_sku_name"]) != article
             or (by_id[f]["order_status"] or "open") not in ("open", "partial")]
    if wrong:
        raise ProjectionRefusal(
            409, "so_row_mismatch",
            (f"Only open SOs of {line['entity'].upper()} for {line['fg_sku_name']} can be linked; "
             f"{len(wrong)} of the ticked rows are not."),
            so_fulfillment_ids=wrong)

    parts = split_link(unlinked_kg, unlinked_u,
                       [(f, by_id[f]["pending_qty_kg"], by_id[f]["pending_qty_units"]) for f in fids])
    if not parts:
        raise ProjectionRefusal(409, "so_no_pending", "None of the ticked SOs has kg left to plan.")

    from app.modules.production.services import fulfillment_v2
    for f, k, u in parts:
        await conn.execute(
            """
            UPDATE so_fulfillment_v2
               SET planned_qty_kg    = planned_qty_kg    + $1,
                   planned_qty_units = planned_qty_units + $2
             WHERE so_fulfillment_id = $3
            """,
            k, u, f,
        )
        await conn.execute(
            """
            INSERT INTO plan_line_so_link
                   (plan_line_id, so_fulfillment_id, qty_kg, qty_units, linked_by, linked_by_user_id)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (plan_line_id, so_fulfillment_id) DO UPDATE
               SET qty_kg    = plan_line_so_link.qty_kg    + EXCLUDED.qty_kg,
                   qty_units = plan_line_so_link.qty_units + EXCLUDED.qty_units,
                   linked_by = EXCLUDED.linked_by,
                   linked_by_user_id = EXCLUDED.linked_by_user_id,
                   linked_at = now()
            """,
            plan_line_id, f, k, u, actor, actor_user_id,
        )
        await fulfillment_v2.log_so_revision(
            conn, f, "qty_change", None, f"+{k:.3f} kg (projection {pid} linked)", "Link SO", actor)

    all_fids = list(dict.fromkeys([*(int(x) for x in (line["linked_so_fulfillment_ids"] or [])),
                                   *links.keys(), *(f for f, _, _ in parts)]))
    customer = await _customers(conn, all_fids)
    await conn.execute(
        "UPDATE production_plan_line_v2 SET linked_so_fulfillment_ids = $2, customer_name = $3 "
        "WHERE plan_line_id = $1",
        plan_line_id, all_fids, customer,
    )
    await conn.execute(
        "UPDATE job_card_v2 SET customer_name = $2, updated_at = now() "
        "WHERE plan_line_id = $1 AND deleted_at IS NULL",
        plan_line_id, customer,
    )
    taken_kg = round(sum(k for _, k, _ in parts), 3)
    taken_u = round(sum(u for _, _, u in parts), 3)
    return {
        "plan_line_id": plan_line_id,
        "projection_id": pid,
        "linked": [{"so_fulfillment_id": f, "so_number": by_id[f]["so_number"],
                    "customer_name": by_id[f]["customer_name"], "qty_kg": k, "qty_units": u}
                   for f, k, u in parts],
        "unlinked_kg": round(unlinked_kg - taken_kg, 3),
        "unlinked_units": round(max(0.0, unlinked_u - taken_u), 3),
        "customer_name": customer,
    }


# ── Qty changes and cancel (so_reservation hands projection lines here) ───

async def _give_back(conn, plan_line_id, gives: dict) -> None:
    """Take `gives` {row: (kg, pcs)} off the SO rows and off the line's link
    rows; drop link rows left holding nothing."""
    for f, (k, u) in gives.items():
        # GREATEST(0, ...): a row some earlier bug left holding less never goes negative.
        await conn.execute(
            """
            UPDATE so_fulfillment_v2
               SET planned_qty_kg    = GREATEST(0, planned_qty_kg    - $1),
                   planned_qty_units = GREATEST(0, planned_qty_units - $2)
             WHERE so_fulfillment_id = $3
            """,
            k, u, f,
        )
        await conn.execute(
            """
            UPDATE plan_line_so_link
               SET qty_kg    = GREATEST(0, qty_kg    - $3),
                   qty_units = GREATEST(0, qty_units - $4)
             WHERE plan_line_id = $1 AND so_fulfillment_id = $2
            """,
            plan_line_id, f, k, u,
        )
    if gives:
        await conn.execute(
            "DELETE FROM plan_line_so_link WHERE plan_line_id = $1 "
            "AND qty_kg < 0.0005 AND qty_units < 0.0005",
            plan_line_id,
        )


async def resize_line(conn, plan_line_id, projection_id, *, new_kg, new_units,
                      delta_kg: float = 0.0) -> dict:
    """A projection line's qty is changing to (new_kg, new_units).

    More kg is more of the projection: refused (ProjectionOverOrder) when the
    projection hasn't it left. Less comes off the unlinked part first; only
    what goes below the linked kg / pcs is given back to the SO rows, in
    proportion to what each holds. The SO's own ordered qty never changes.
    Returns {"released": {row: (kg, pcs)}}."""
    if _f(delta_kg) > _STEP:
        row = await _locked_projection(conn, projection_id, plan_line_id)
        if row is None or row["deleted_at"] is not None:
            raise ProjectionOverOrder(
                f"Projection {projection_id} was deleted, so this order can't grow.")
        left = round(_f(row["quantity_kg"]) - _f(row["ordered_kg"]), 3)
        if round(_f(new_kg), 3) > left + _STEP:
            raise ProjectionOverOrder(
                f"Projection {projection_id} has {_kg(max(left, 0))} kg left for this order; "
                f"{_kg(new_kg)} kg was asked for.")
    gives = trim_links(await _links(conn, plan_line_id), new_kg=new_kg, new_units=new_units)
    await _give_back(conn, plan_line_id, gives)
    return {"released": gives}


async def release_line(conn, plan_line_id) -> dict[int, tuple[float, float]]:
    """A projection line's plan is cancelled or deleted: give back exactly what
    it has linked (the unlinked part was never reserved) and drop its link
    rows. Returns {row: (kg, pcs)} as so_reservation.release does."""
    links = await _links(conn, plan_line_id)
    await _give_back(conn, plan_line_id, links)
    return links


# ── Reads for SO Creation ─────────────────────────────────────────────────

def _plain(v):
    """A JSON-safe value: numbers as float, dates / times as ISO text."""
    from datetime import date, datetime
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def _row(r) -> dict:
    return {k: _plain(v) for k, v in dict(r).items()}


async def list_projection_orders(conn) -> dict:
    """Live projections with what has been ordered against them and each live
    process order (plan not cancelled) with its linked / unlinked kg. Listed:
    a projection with kg left to order, or an order with kg left to link.
    Newest projection first. A projection has no entity: its orders carry
    theirs.

    sku_uom_kg is the article's all_sku.uom (kg in one pc), so SO Creation
    gives a projection card its pcs as kg / uom; None when the master has no
    uom above 0 for it. The master is reloaded from Tally, so the saved name
    is matched first and the saved sku_id only when no row has that name."""
    projections = await conn.fetch(
        """
        SELECT p.projection_id, p.customer_name, p.article_name, p.quantity_kg, p.value_inr,
               p.created_at,
               (SELECT s.uom FROM all_sku s
                 WHERE s.uom > 0
                   AND (lower(trim(s.particulars)) = lower(trim(p.article_name))
                        OR s.sku_id = p.sku_id)
                 ORDER BY (lower(trim(s.particulars)) = lower(trim(p.article_name))) DESC,
                          (s.sku_id = p.sku_id) DESC NULLS LAST, s.sku_id DESC
                 LIMIT 1) AS sku_uom_kg
          FROM projection p
         WHERE p.deleted_at IS NULL
         ORDER BY p.created_at DESC, p.projection_id DESC
        """
    )
    ids = [r["projection_id"] for r in projections]
    orders = await conn.fetch(
        """
        SELECT l.projection_id, l.plan_line_id, l.plan_id, pp.status AS plan_status,
               pp.entity, pp.warehouse, l.planned_qty_kg, l.planned_qty_units,
               COALESCE(k.kg, 0) AS linked_kg, COALESCE(k.units, 0) AS linked_units,
               ARRAY(SELECT DISTINCT h.so_number
                       FROM plan_line_so_link k2
                       JOIN so_fulfillment_v2 sf ON sf.so_fulfillment_id = k2.so_fulfillment_id
                       JOIN so_line sl ON sl.so_line_id = sf.so_line_id
                       JOIN so_header h ON h.so_id = sl.so_id
                      WHERE k2.plan_line_id = l.plan_line_id
                        AND h.so_number IS NOT NULL) AS so_numbers
          FROM production_plan_line_v2 l
          JOIN production_plan_v2 pp ON pp.plan_id = l.plan_id
          LEFT JOIN (SELECT plan_line_id, SUM(qty_kg) AS kg, SUM(qty_units) AS units
                       FROM plan_line_so_link GROUP BY plan_line_id) k
                 ON k.plan_line_id = l.plan_line_id
         WHERE l.projection_id = ANY($1::bigint[])
           AND pp.status <> 'cancelled'
         ORDER BY l.plan_line_id DESC
        """,
        ids,
    ) if ids else []
    by_projection: dict[int, list[dict]] = {}
    for o in orders:
        d = _row(o)
        d["so_numbers"] = list(o["so_numbers"] or [])
        d["unlinked_kg"] = round(_f(o["planned_qty_kg"]) - _f(o["linked_kg"]), 3)
        d["unlinked_units"] = round(_f(o["planned_qty_units"]) - _f(o["linked_units"]), 3)
        by_projection.setdefault(o["projection_id"], []).append(d)
    out = []
    for p in projections:
        mine = by_projection.get(p["projection_id"], [])
        ordered = round(sum(o["planned_qty_kg"] for o in mine), 3)
        remaining = round(_f(p["quantity_kg"]) - ordered, 3)
        if remaining <= _STEP and not any(o["unlinked_kg"] > _STEP for o in mine):
            continue
        out.append({**_row(p), "ordered_kg": ordered, "remaining_kg": remaining, "orders": mine})
    return {"projections": out}


async def so_candidates(conn, plan_line_id: int) -> dict:
    """The SO rows a projection line can be linked to: same entity and article,
    open, with kg pending. The projection's customer first, then the earliest
    delivery date."""
    line = await conn.fetchrow(
        """
        SELECT l.plan_line_id, l.projection_id, l.fg_sku_name, l.planned_qty_kg,
               l.planned_qty_units, p.entity, p.status AS plan_status,
               pr.customer_name AS projection_customer,
               COALESCE((SELECT SUM(k.qty_kg) FROM plan_line_so_link k
                          WHERE k.plan_line_id = l.plan_line_id), 0) AS linked_kg,
               COALESCE((SELECT SUM(k.qty_units) FROM plan_line_so_link k
                          WHERE k.plan_line_id = l.plan_line_id), 0) AS linked_units
          FROM production_plan_line_v2 l
          JOIN production_plan_v2 p ON p.plan_id = l.plan_id
          LEFT JOIN projection pr ON pr.projection_id = l.projection_id
         WHERE l.plan_line_id = $1
        """,
        plan_line_id,
    )
    if line is None:
        raise ProjectionRefusal(404, "line_not_found", f"Process order line {plan_line_id} was not found.")
    if line["projection_id"] is None:
        raise ProjectionRefusal(409, "not_a_projection_line",
                                "This process order was made for an SO, not a projection; "
                                "there is nothing to link.")
    rows = await conn.fetch(
        r"""
        SELECT v.so_fulfillment_id, h.so_number, h.so_date, v.customer_name,
               v.deadline_date AS delivery_deadline, v.pending_qty_kg, v.pending_qty_units
          FROM so_fulfillment_v2 v
          LEFT JOIN so_line   sl ON sl.so_line_id = v.so_line_id
          LEFT JOIN so_header h  ON h.so_id       = sl.so_id
         WHERE lower(v.entity) = lower($1)
           AND lower(regexp_replace(btrim(v.fg_sku_name), '\s+', ' ', 'g')) = $2
           AND v.order_status IN ('open', 'partial')
           AND v.pending_qty_kg > 0.0005
         ORDER BY (lower(regexp_replace(btrim(v.customer_name), '\s+', ' ', 'g')) = $3) DESC,
                  v.deadline_date NULLS LAST, v.so_fulfillment_id
         LIMIT 200
        """,
        line["entity"], _norm(line["fg_sku_name"]), _norm(line["projection_customer"]),
    )
    return {
        "plan_line_id": plan_line_id,
        "projection_id": line["projection_id"],
        "projection_customer": line["projection_customer"],
        "entity": line["entity"],
        "article": line["fg_sku_name"],
        "plan_status": line["plan_status"],
        "unlinked_kg": round(_f(line["planned_qty_kg"]) - _f(line["linked_kg"]), 3),
        "unlinked_units": round(_f(line["planned_qty_units"]) - _f(line["linked_units"]), 3),
        "rows": [_row(r) for r in rows],
    }


async def projection_bom(conn, projection_id: int) -> dict:
    """The active BOM of a projection's article, in the shape SO Creation's
    plan builder reads from an SO row's detail (fulfillment_v2.
    get_fulfillment_detail's `bom`), with no per-SO overrides, plus the pack
    size (default pcs = kg / pack size)."""
    p = await conn.fetchrow(
        "SELECT projection_id, article_name FROM projection WHERE projection_id = $1 "
        "AND deleted_at IS NULL",
        projection_id,
    )
    if p is None:
        raise ProjectionRefusal(404, "projection_not_found",
                                f"Projection {projection_id} was not found. It may have been deleted.")
    bom = await conn.fetchrow(
        """
        SELECT bom_id, floors, pack_size_kg
          FROM bom_header
         WHERE fg_sku_name ILIKE $1 AND is_active = TRUE
         ORDER BY version DESC LIMIT 1
        """,
        p["article_name"],
    )
    routes, lines = [], []
    if bom is not None:
        routes = [{
            "step_number": r["step_number"], "process_name": r["process_name"], "stage": r["stage"],
            "std_time_min": _plain(r["std_time_min"]),
            "loss_pct": _plain(r["loss_pct"]) if r["loss_pct"] is not None else 0.0,
            "machine_type": r["machine_type"],
        } for r in await conn.fetch(
            "SELECT step_number, process_name, stage, std_time_min, loss_pct, machine_type "
            "FROM bom_process_route WHERE bom_id = $1 ORDER BY step_number",
            bom["bom_id"],
        )]
        lines = [{**_row(r), "is_removed": False} for r in await conn.fetch(
            "SELECT bom_line_id, material_sku_name, item_type, quantity_per_unit, loss_pct, uom, "
            "godown FROM bom_line WHERE bom_id = $1 ORDER BY line_number",
            bom["bom_id"],
        )]
    return {
        "projection_id": projection_id,
        "article_name": p["article_name"],
        "bom": {
            "bom_id": bom["bom_id"] if bom else None,
            "bom_note": None if bom else "No BOM found",
            "process_routes": routes,
            "lines": lines,
            "floors": list(bom["floors"] or []) if bom else [],
            "pack_size_kg": _plain(bom["pack_size_kg"]) if bom else None,
        },
    }
