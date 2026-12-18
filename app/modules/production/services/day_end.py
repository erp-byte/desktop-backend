"""Day-End operations — dispatch, balance scan, missing scan alerts.

18. Day-End Dispatch — record dispatch qty, sign-offs, summary
19. Balance Scan — physical count vs system, variance handling, reconciliation

Day-end dispatch covers both job card versions. v2 (job_card_v2, the live one)
is read from its own tables and dispatched through the Plan List's FG dispatch
(fg_dispatch_service.dispatch_fg), which records whole packaging batches in
fg_dispatch_log_v2. v1 (job_card) is read only where its tables still exist.
"""

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.modules.production.services import fg_dispatch_service
from app.webhooks import events

logger = logging.getLogger(__name__)

VARIANCE_THRESHOLD_PCT = 2.0
FLOORS_REQUIRING_SCAN = ['rm_store', 'pm_store', 'production_floor', 'fg_store']

IST = ZoneInfo("Asia/Kolkata")


def ist_today() -> date:
    return datetime.now(IST).date()


async def _has_table(conn, name: str) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass($1::text) IS NOT NULL", name))


# ---------------------------------------------------------------------------
# 18. Day-End Dispatch
# ---------------------------------------------------------------------------

# Final-stage (packaging) v2 cards completed on the IST day $2. end_time is the
# completion stamp (set on complete, kept on close); updated_at covers a card
# that somehow has none. Off-grade follows job_card_v2's accounting roll-up:
# every byproduct except control sample, wastage, legacy balance_material and
# the PM (pieces) buckets.
_V2_SUMMARY_SQL = """
    SELECT jc.job_card_id, jc.job_card_number, jc.fg_sku_name, jc.customer_name,
           jc.batch_number, jc.planned_qty_kg, jc.planned_qty_units, jc.uom,
           jc.step_number, jc.status, jc.plan_id, jc.plan_line_id,
           jc.factory, jc.floor, jc.dispatched_to_next_kg,
           COALESCE(jc.end_time, jc.updated_at) AS completed_at,
           o.out_kg, o.out_units, o.loss_kg, o.rm_kg,
           bp.offgrade_kg, bp.wastage_kg
      FROM job_card_v2 jc
      LEFT JOIN LATERAL (
           SELECT SUM(x.output_qty_kg) AS out_kg, SUM(x.output_qty_units) AS out_units,
                  SUM(x.process_loss_kg) AS loss_kg, SUM(x.rm_consumed_kg) AS rm_kg
             FROM job_card_output_v2 x
            WHERE x.job_card_id = jc.job_card_id AND x.output_kind = 'FG'
              AND x.deleted_at IS NULL
      ) o ON TRUE
      LEFT JOIN LATERAL (
           SELECT SUM(y.quantity) FILTER (
                      WHERE y.category NOT IN ('control_sample', 'wastage', 'balance_material')
                        AND LEFT(y.category, 3) <> 'pm_') AS offgrade_kg,
                  SUM(y.quantity) FILTER (WHERE y.category = 'wastage') AS wastage_kg
             FROM job_card_byproducts_v2 y
            WHERE y.job_card_id = jc.job_card_id AND y.deleted_at IS NULL
      ) bp ON TRUE
     WHERE LOWER(jc.entity) = LOWER($1)
       AND jc.output_kind = 'FG'
       AND jc.deleted_at IS NULL
       AND jc.status IN ('completed', 'closed')
       AND (COALESCE(jc.end_time, jc.updated_at) AT TIME ZONE 'Asia/Kolkata')::date = $2
     ORDER BY COALESCE(jc.end_time, jc.updated_at), jc.job_card_id
"""

# What the Plan List / day-end FG dispatch already recorded, per card and batch.
_V2_SENT_SQL = """
    SELECT job_card_id, batch_id, SUM(qty_kg) AS qty_kg
      FROM fg_dispatch_log_v2
     WHERE job_card_id = ANY($1::bigint[])
     GROUP BY job_card_id, batch_id
"""


def _f(v) -> float:
    return round(float(v or 0), 3)


async def _v2_sent_by_batch(conn, job_card_ids) -> dict[int, dict[int, float]]:
    ids = sorted({int(i) for i in job_card_ids})
    if not ids:
        return {}
    out: dict[int, dict[int, float]] = {}
    for r in await conn.fetch(_V2_SENT_SQL, ids):
        out.setdefault(r["job_card_id"], {})[r["batch_id"]] = _f(r["qty_kg"])
    return out


def _v2_item(r, batches: list[dict], sent: dict[int, float]) -> dict:
    out_kg = _f(r["out_kg"])
    offgrade = _f(r["offgrade_kg"])
    rm_kg = _f(r["rm_kg"])
    made = sum(b["qty_kg"] for b in batches)
    dispatched = sum(sent.values())
    return {
        "source": "v2",
        "job_card_id": r["job_card_id"],
        "job_card_number": r["job_card_number"],
        "fg_sku_name": r["fg_sku_name"],
        "customer_name": r["customer_name"],
        "batch_number": r["batch_number"],
        "batch_size_kg": _f(r["planned_qty_kg"]),
        "step_number": r["step_number"],
        "status": r["status"],
        "plan_id": r["plan_id"],
        "plan_line_id": r["plan_line_id"],
        "factory": r["factory"],
        "floor": r["floor"],
        "uom": r["uom"],
        "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
        "fg_expected_units": float(r["planned_qty_units"]) if r["planned_qty_units"] is not None else None,
        "fg_actual_units": float(r["out_units"]) if r["out_units"] is not None else None,
        "fg_expected_kg": _f(r["planned_qty_kg"]),
        "fg_actual_kg": out_kg,
        "process_loss_kg": _f(r["loss_kg"]),
        "net_output_kg": round(out_kg + offgrade, 3),
        "yield_pct": round(out_kg / rm_kg * 100, 3) if rm_kg > 0 else None,
        "offgrade_kg": offgrade,
        "wastage_kg": _f(r["wastage_kg"]),
        # FG sent out through the FG dispatch log (Plan List or day end).
        "dispatch_qty": round(dispatched, 3),
        "dispatched_to_next_kg": _f(r["dispatched_to_next_kg"]),
        "undispatched_kg": round(max(made - dispatched, 0.0), 3),
        "batches": [{**b, "dispatched": b["batch_id"] in sent,
                     "dispatched_kg": sent.get(b["batch_id"], 0.0)} for b in batches],
    }


async def _v1_summary_rows(conn, entity: str, d: date) -> list[dict]:
    """The v1 cards (job_card), where those tables still exist."""
    for t in ("job_card", "production_order", "job_card_output", "job_card_byproduct"):
        if not await _has_table(conn, t):
            return []
    rows = await conn.fetch(
        """
        SELECT jc.job_card_id, jc.job_card_number, jc.fg_sku_name, jc.customer_name,
               jc.batch_number, jc.batch_size_kg, jc.step_number, jc.status,
               o.fg_expected_units, o.fg_actual_units, o.fg_expected_kg, o.fg_actual_kg,
               o.process_loss_kg, o.net_output_kg, o.yield_pct,
               COALESCE(bp.total_bp_kg, 0) AS offgrade_kg,
               jc.dispatched_to_next_kg AS dispatch_qty
        FROM job_card jc
        JOIN production_order po ON jc.prod_order_id = po.prod_order_id
        LEFT JOIN job_card_output o ON jc.job_card_id = o.job_card_id
        LEFT JOIN (
            SELECT job_card_id, SUM(quantity_kg) AS total_bp_kg
            FROM job_card_byproduct GROUP BY job_card_id
        ) bp ON bp.job_card_id = jc.job_card_id
        WHERE jc.entity = $1
          AND jc.step_number = po.total_stages
          AND jc.status IN ('completed', 'closed')
          AND DATE(jc.end_time) = $2
        ORDER BY jc.end_time
        """,
        entity, d,
    )

    return [{**dict(r), "source": "v1"} for r in rows]


async def get_day_end_summary(conn, entity: str, target_date: date | None = None) -> dict:
    """The day's completed final-stage job cards with output data: v2 packaging
    cards (job_card_v2, output_kind 'FG') and any v1 ones. The day is the IST
    calendar day; it defaults to today in IST."""
    d = target_date or ist_today()

    items = await _v1_summary_rows(conn, entity, d)

    v2_rows = list(await conn.fetch(_V2_SUMMARY_SQL, entity, d))
    sent = await _v2_sent_by_batch(conn, [r["job_card_id"] for r in v2_rows])
    for r in v2_rows:
        batches = await fg_dispatch_service._batches_for_jc(conn, r["job_card_id"])
        items.append(_v2_item(r, batches, sent.get(r["job_card_id"], {})))

    total_fg_kg = sum(float(r.get('fg_actual_kg') or 0) for r in items)
    total_dispatch = sum(float(r.get('dispatch_qty') or 0) for r in items)
    total_loss = sum(float(r.get('process_loss_kg') or 0) for r in items)
    total_offgrade = sum(float(r.get('offgrade_kg') or 0) for r in items)

    return {
        "date": str(d),
        "entity": entity,
        "completed_orders": len(items),
        "total_fg_output_kg": round(total_fg_kg, 3),
        "total_dispatch_kg": round(total_dispatch, 3),
        "total_process_loss_kg": round(total_loss, 3),
        "total_offgrade_kg": round(total_offgrade, 3),
        "items": items,
    }


async def _dispatch_refusal(conn, job_card_id: int, qty) -> dict | None:
    """Refusal for a day-end dispatch of `qty` kg from this (v1) card: it is
    capped at the card's recorded output (job_card_output.fg_actual_kg). The
    dispatch SETS dispatched_to_next_kg, so the cap is the output itself."""
    from app.modules.production.services.job_card_v2 import SEND_ON_EPS_KG
    if not await _has_table(conn, "job_card"):
        row = None      # v1 tables dropped on this database
    else:
        row = await conn.fetchrow(
            "SELECT jc.job_card_number, o.fg_actual_kg FROM job_card jc "
            "LEFT JOIN job_card_output o ON o.job_card_id = jc.job_card_id "
            "WHERE jc.job_card_id = $1",
            job_card_id,
        )
    if row is None:
        return {"error": "job_card_not_found", "job_card_id": job_card_id,
                "message": f"Job card {job_card_id} was not found, so nothing was dispatched."}
    card = row["job_card_number"] or job_card_id
    made = round(float(row["fg_actual_kg"] or 0), 3)
    if made <= SEND_ON_EPS_KG:
        return {"error": "no_output", "job_card_id": job_card_id,
                "message": (f"Job card {card} has no output saved yet. Save its output "
                            "before dispatching it; nothing was dispatched.")}
    want = round(float(qty or 0), 3)
    if want > made + SEND_ON_EPS_KG:
        return {"error": "over_dispatch", "job_card_id": job_card_id,
                "produced_kg": made, "dispatch_qty": want,
                "message": (f"Job card {card} made {made:.3f} kg, so {want:.3f} kg can't be "
                            f"dispatched from it. Dispatch {made:.3f} kg or less; nothing was "
                            "dispatched.")}
    return None


_V2_CARD_SQL = """
    SELECT job_card_id, job_card_number, plan_line_id, output_kind, entity, status
      FROM job_card_v2
     WHERE job_card_id = $1 AND deleted_at IS NULL
"""


def _batch_list(batches: list[dict]) -> str:
    return ", ".join(f"batch {b['batch_number']} = {b['qty_kg']:.3f} kg" for b in batches) or "none"


async def _v2_dispatch_plan(conn, card, d: dict, entity: str, taken: set) -> dict:
    """Which whole batches of this v2 packaging card a day-end dispatch sends,
    or a refusal. dispatch_fg records a batch's whole output, so the qty must be
    made of whole batches: `batch_id` names one; without it the card's batches
    not yet dispatched are taken oldest first until they make up `dispatch_qty`.
    A batch goes out once, and never more than the card made."""
    from app.modules.production.services.job_card_v2 import SEND_ON_EPS_KG as EPS
    jc_id = card["job_card_id"]
    label = card["job_card_number"] or jc_id
    if card["output_kind"] != "FG":
        return {"error": "not_final_stage", "job_card_id": jc_id,
                "message": (f"Job card {label} is not a packaging (finished goods) card. Only "
                            "finished goods are dispatched at day end; nothing was dispatched.")}
    if entity and (card["entity"] or "").lower() != entity.strip().lower():
        return {"error": "wrong_entity", "job_card_id": jc_id,
                "message": (f"Job card {label} belongs to {card['entity']}, not {entity}; "
                            "nothing was dispatched.")}

    batches = await fg_dispatch_service._batches_for_jc(conn, jc_id)
    sent = (await _v2_sent_by_batch(conn, [jc_id])).get(jc_id, {})
    made = round(sum(b["qty_kg"] for b in batches), 3)
    if made <= EPS:
        return {"error": "no_output", "job_card_id": jc_id,
                "message": (f"Job card {label} has no output saved yet. Save its output "
                            "before dispatching it; nothing was dispatched.")}
    free = [b for b in batches
            if b["batch_id"] not in sent and b["batch_id"] not in taken and b["qty_kg"] > EPS]
    left = round(sum(b["qty_kg"] for b in free), 3)
    want = round(float(d.get("dispatch_qty") or 0), 3)

    batch_id = d.get("batch_id")
    if batch_id is not None:
        b = next((x for x in batches if x["batch_id"] == batch_id), None)
        if b is None:
            return {"error": "batch_not_found", "job_card_id": jc_id, "batch_id": batch_id,
                    "message": f"Batch {batch_id} is not on job card {label}; nothing was dispatched."}
        name = f"Batch {b['batch_number']} of job card {label}"
        if batch_id in sent or batch_id in taken:
            return {"error": "batch_already_dispatched", "job_card_id": jc_id, "batch_id": batch_id,
                    "message": f"{name} is already dispatched; nothing was dispatched."}
        made_b = round(b["qty_kg"], 3)
        if made_b <= EPS:
            return {"error": "no_output", "job_card_id": jc_id, "batch_id": batch_id,
                    "message": f"{name} has no output saved yet; nothing was dispatched."}
        if want > made_b + EPS:
            return {"error": "over_dispatch", "job_card_id": jc_id, "batch_id": batch_id,
                    "produced_kg": made_b, "dispatch_qty": want,
                    "message": (f"{name} made {made_b:.3f} kg, so {want:.3f} kg can't be "
                                f"dispatched from it. Dispatch {made_b:.3f} kg or less; nothing "
                                "was dispatched.")}
        if made_b - want > EPS:
            return {"error": "not_whole_batches", "job_card_id": jc_id, "batch_id": batch_id,
                    "dispatch_qty": want,
                    "message": (f"{name} made {made_b:.3f} kg and a batch is dispatched whole, "
                                f"so dispatch {made_b:.3f} kg for it; nothing was dispatched.")}
        return {"plan_line_id": card["plan_line_id"], "job_card_id": jc_id, "batches": [b]}

    if want <= EPS:
        return {"skip": True}       # nothing entered for this card
    if want > left + EPS:
        return {"error": "over_dispatch", "job_card_id": jc_id,
                "produced_kg": made, "dispatched_kg": round(sum(sent.values()), 3),
                "dispatch_qty": want,
                "message": (f"Job card {label} made {made:.3f} kg and {left:.3f} kg of it is not "
                            f"dispatched yet, so {want:.3f} kg can't be dispatched. Dispatch "
                            f"{left:.3f} kg or less; nothing was dispatched.")}
    chosen, total = [], 0.0
    for b in sorted(free, key=lambda x: (x["batch_number"] is None, x["batch_number"] or 0)):
        if total >= want - EPS:
            break
        chosen.append(b)
        total += b["qty_kg"]
    if abs(total - want) > EPS:
        return {"error": "not_whole_batches", "job_card_id": jc_id, "dispatch_qty": want,
                "message": (f"Job card {label} is dispatched by whole batches, oldest first "
                            f"({_batch_list(free)} not dispatched yet), so {want:.3f} kg can't "
                            "be sent. Enter a total of whole batches or name the batch; nothing "
                            "was dispatched.")}
    return {"plan_line_id": card["plan_line_id"], "job_card_id": jc_id, "batches": chosen}


async def bulk_dispatch(conn, dispatches: list[dict], entity: str,
                        dispatched_by: str | None = None) -> dict:
    """Bulk update dispatch quantity for multiple job cards.

    v2 cards (job_card_v2) are dispatched through fg_dispatch_service.dispatch_fg,
    the Plan List's Dispatch: one fg_dispatch_log_v2 row and email per batch.
    A dispatch item may name `source` ('v1' / 'v2'); without it a live v2 card
    with that id is taken first, then v1.

    v1: the legacy `job_card_output.dispatch_qty` column was removed by
    migration 011. Dispatch quantity is now tracked on the job_card row itself
    via `dispatched_to_next_kg`. The side-effects below (fulfillment update,
    floor_movement audit, fg_store deduction) are still authoritative.

    Each dispatch is capped at its card's recorded output, and refused for a
    card with none (it used to take any qty). Every card is checked before the
    first write, so a refusal leaves the whole request unwritten.
    """
    plans: list[tuple[dict, dict | None]] = []
    taken: set = set()      # v2 batches already picked in this request
    for d in dispatches:
        card = None
        if d.get('source') != 'v1':
            card = await conn.fetchrow(_V2_CARD_SQL, d['job_card_id'])
        if card is not None:
            plan = await _v2_dispatch_plan(conn, card, d, entity, taken)
            if plan.get("error"):
                return plan
            if plan.get("skip"):
                continue
            taken.update(b["batch_id"] for b in plan["batches"])
            plans.append((d, plan))
            continue
        if d.get('source') == 'v2':
            return {"error": "job_card_not_found", "job_card_id": d['job_card_id'],
                    "message": f"Job card {d['job_card_id']} was not found, so nothing was dispatched."}
        refusal = await _dispatch_refusal(conn, d['job_card_id'], d['dispatch_qty'])
        if refusal is not None:
            return refusal
        plans.append((d, None))

    updated = 0
    v2_sent: list[dict] = []
    for d, plan in plans:
        if plan is not None:
            for b in plan["batches"]:
                res = await fg_dispatch_service.dispatch_fg(
                    conn, plan["plan_line_id"], batch_id=b["batch_id"],
                    num_boxes=d.get("num_boxes"),
                    customer_location=d.get("customer_location"),
                    vehicle_number=d.get("vehicle_number"),
                    transporter=d.get("transporter"),
                    transport_location=d.get("transport_location"),
                    dispatched_by=dispatched_by,
                )
                if res.get("error"):
                    return {**res, "job_card_id": plan["job_card_id"]}
                v2_sent.append({"job_card_id": plan["job_card_id"], "batch_id": b["batch_id"],
                                "batch_number": b["batch_number"], "qty_kg": b["qty_kg"],
                                "dispatch_id": res.get("dispatch_id"),
                                "email_sent": res.get("email_sent")})
            updated += 1
            continue

        jc_id = d['job_card_id']
        qty = d['dispatch_qty']

        # Record dispatch qty on the job_card row (replaces the removed
        # job_card_output.dispatch_qty column).
        await conn.execute(
            "UPDATE job_card SET dispatched_to_next_kg = $2 WHERE job_card_id = $1",
            jc_id, qty,
        )

        # Update fulfillment dispatched_qty
        jc = await conn.fetchrow(
            "SELECT prod_order_id, fg_sku_name, entity FROM job_card WHERE job_card_id = $1", jc_id,
        )
        if jc:
            order = await conn.fetchrow(
                "SELECT plan_line_id FROM production_order WHERE prod_order_id = $1", jc['prod_order_id'],
            )
            if order and order['plan_line_id']:
                pl = await conn.fetchrow(
                    "SELECT linked_so_fulfillment_ids FROM production_plan_line WHERE plan_line_id = $1",
                    order['plan_line_id'],
                )
                if pl and pl['linked_so_fulfillment_ids']:
                    for fid in pl['linked_so_fulfillment_ids']:
                        await conn.execute(
                            "UPDATE so_fulfillment SET dispatched_qty_kg = dispatched_qty_kg + $2, updated_at = NOW() WHERE fulfillment_id = $1",
                            fid, qty,
                        )

            # Floor movement: fg_store → dispatched
            await conn.execute(
                """
                INSERT INTO floor_movement (sku_name, from_location, to_location, quantity_kg, reason, job_card_id, entity)
                VALUES ($1, 'fg_store', 'dispatched', $2, 'dispatch', $3, $4)
                """,
                jc['fg_sku_name'], qty, jc_id, entity,
            )

            # Deduct from fg_store
            await conn.execute(
                """
                UPDATE floor_inventory SET quantity_kg = GREATEST(0, quantity_kg - $2), last_updated = NOW()
                WHERE sku_name = $1 AND floor_location = 'fg_store' AND entity = $3
                """,
                jc['fg_sku_name'], qty, entity,
            )

        updated += 1

    logger.info("Day-end dispatch: %d job cards updated", updated)
    return {"updated": updated, "dispatches": v2_sent}


# ---------------------------------------------------------------------------
# 19. Balance Scan
# ---------------------------------------------------------------------------

async def submit_balance_scan(conn, floor_location: str, entity: str,
                               submitted_by: str, scan_lines: list[dict]) -> dict:
    """Submit a day-end balance scan for a floor."""

    today = date.today()

    # Get system quantities for this floor
    sys_items = await conn.fetch(
        "SELECT sku_name, item_type, quantity_kg FROM floor_inventory WHERE floor_location = $1 AND entity = $2 AND quantity_kg > 0",
        floor_location, entity,
    )
    sys_map = {r['sku_name']: float(r['quantity_kg']) for r in sys_items}

    total_system = sum(sys_map.values())
    total_scanned = sum(float(sl.get('scanned_qty_kg', 0)) for sl in scan_lines)
    total_variance = total_scanned - total_system

    # Create scan header
    scan_id = await conn.fetchval(
        """
        INSERT INTO day_end_balance_scan (
            floor_location, scan_date, submitted_by, submitted_at,
            total_system_qty, total_scanned_qty, total_variance, status, entity
        ) VALUES ($1, $2, $3, NOW(), $4, $5, $6, 'submitted', $7)
        ON CONFLICT (floor_location, scan_date, entity) DO UPDATE SET
            submitted_by = $3, submitted_at = NOW(),
            total_system_qty = $4, total_scanned_qty = $5, total_variance = $6, status = 'submitted'
        RETURNING scan_id
        """,
        floor_location, today, submitted_by, total_system, total_scanned, total_variance, entity,
    )

    # Create scan line items
    variance_flags = 0
    for sl in scan_lines:
        sku = sl['sku_name']
        scanned = float(sl.get('scanned_qty_kg', 0))
        system = sys_map.get(sku, 0)
        var_kg = scanned - system
        var_pct = (var_kg / system * 100) if system > 0 else (100 if scanned > 0 else 0)
        line_status = 'ok'

        if abs(var_pct) > VARIANCE_THRESHOLD_PCT:
            line_status = 'variance_detected'
            variance_flags += 1

        await conn.execute(
            """
            INSERT INTO day_end_balance_scan_line (
                scan_id, sku_name, item_type, system_qty_kg, scanned_qty_kg,
                variance_kg, variance_pct, scanned_box_ids, variance_reason, status
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """,
            scan_id, sku, sl.get('item_type'), system, scanned,
            round(var_kg, 3), round(var_pct, 3),
            sl.get('scanned_box_ids'), sl.get('variance_reason'),
            line_status,
        )

    # Update scan status if variances found
    if variance_flags > 0:
        await conn.execute(
            "UPDATE day_end_balance_scan SET status = 'variance_flagged' WHERE scan_id = $1", scan_id,
        )
        # Create alert
        await conn.execute(
            """
            INSERT INTO store_alert (alert_type, target_team, message, related_id, related_type, entity)
            VALUES ('balance_variance', 'stores', $1, $2, 'balance_scan', $3)
            """,
            f"Balance variance on {floor_location}: {variance_flags} item(s) exceed {VARIANCE_THRESHOLD_PCT}% threshold. Review required.",
            scan_id, entity,
        )

    logger.info("Balance scan submitted: floor=%s, %d items, %d variance flags", floor_location, len(scan_lines), variance_flags)
    return {
        "scan_id": scan_id,
        "floor_location": floor_location,
        "scan_date": str(today),
        "items_scanned": len(scan_lines),
        "variance_flags": variance_flags,
        "status": "variance_flagged" if variance_flags > 0 else "submitted",
        "total_system_qty": round(total_system, 3),
        "total_scanned_qty": round(total_scanned, 3),
        "total_variance": round(total_variance, 3),
    }


async def get_scan_status(conn, entity: str, target_date: date | None = None) -> list[dict]:
    """Get today's scan status per floor."""
    d = target_date or date.today()

    results = []
    for floor in FLOORS_REQUIRING_SCAN:
        scan = await conn.fetchrow(
            "SELECT scan_id, status, submitted_by, submitted_at, total_variance FROM day_end_balance_scan WHERE floor_location = $1 AND scan_date = $2 AND entity = $3",
            floor, d, entity,
        )
        results.append({
            "floor_location": floor,
            "scan_date": str(d),
            "submitted": scan is not None,
            "scan_id": scan['scan_id'] if scan else None,
            "status": scan['status'] if scan else "pending",
            "submitted_by": scan['submitted_by'] if scan else None,
            "submitted_at": str(scan['submitted_at']) if scan and scan['submitted_at'] else None,
            "total_variance": float(scan['total_variance']) if scan and scan['total_variance'] else None,
        })

    return results


async def get_scan_detail(conn, scan_id: int) -> dict | None:
    """Get scan detail with all line items."""
    scan = await conn.fetchrow("SELECT * FROM day_end_balance_scan WHERE scan_id = $1", scan_id)
    if not scan:
        return None

    lines = await conn.fetch(
        "SELECT * FROM day_end_balance_scan_line WHERE scan_id = $1 ORDER BY scan_line_id", scan_id,
    )

    result = dict(scan)
    result["lines"] = [dict(l) for l in lines]
    return result


async def reconcile_scan(conn, scan_id: int, reviewed_by: str) -> dict:
    """Reconcile a balance scan — adjust floor_inventory to match physical count."""
    scan = await conn.fetchrow("SELECT * FROM day_end_balance_scan WHERE scan_id = $1", scan_id)
    if not scan:
        return {"error": "not_found"}
    if scan['status'] not in ('submitted', 'variance_flagged'):
        return {"error": "invalid_status", "message": "Can only reconcile submitted/flagged scans"}

    lines = await conn.fetch(
        "SELECT * FROM day_end_balance_scan_line WHERE scan_id = $1 AND status = 'variance_detected'",
        scan_id,
    )

    adjustments = 0
    for line in lines:
        sku = line['sku_name']
        scanned = float(line['scanned_qty_kg'] or 0)
        system = float(line['system_qty_kg'] or 0)
        diff = scanned - system

        if abs(diff) < 0.001:
            continue

        # Adjust floor_inventory
        await conn.execute(
            """
            UPDATE floor_inventory SET quantity_kg = $3, last_updated = NOW()
            WHERE sku_name = $1 AND floor_location = $2 AND entity = $4
            """,
            sku, scan['floor_location'], scanned, scan['entity'],
        )

        # Audit trail
        reason = f"balance_adjustment ({line.get('variance_reason') or 'reconciled'})"
        if diff > 0:
            await conn.execute(
                """
                INSERT INTO floor_movement (sku_name, from_location, to_location, quantity_kg, reason, entity, moved_by)
                VALUES ($1, 'adjustment', $2, $3, $4, $5, $6)
                """,
                sku, scan['floor_location'], abs(diff), reason, scan['entity'], reviewed_by,
            )
        else:
            await conn.execute(
                """
                INSERT INTO floor_movement (sku_name, from_location, to_location, quantity_kg, reason, entity, moved_by)
                VALUES ($1, $2, 'adjustment', $3, $4, $5, $6)
                """,
                sku, scan['floor_location'], abs(diff), reason, scan['entity'], reviewed_by,
            )

        # Update line status
        await conn.execute(
            "UPDATE day_end_balance_scan_line SET status = 'reconciled' WHERE scan_line_id = $1",
            line['scan_line_id'],
        )
        adjustments += 1

    # Update scan header
    await conn.execute(
        "UPDATE day_end_balance_scan SET status = 'reconciled', reviewed_by = $2, reviewed_at = NOW() WHERE scan_id = $1",
        scan_id, reviewed_by,
    )

    # H1: event emits must never fail the business operation.
    try:
        await events.dayend_reconciled(scan['entity'], scan_id=scan_id, floor_location=scan['floor_location'])
    except Exception:
        logger.exception("dayend_reconciled emit failed; swallowing")

    logger.info("Reconciled scan %d: %d adjustments", scan_id, adjustments)
    return {"scan_id": scan_id, "status": "reconciled", "adjustments": adjustments, "reviewed_by": reviewed_by}


async def check_missing_scans(conn, entity: str, target_date: date | None = None) -> dict:
    """Check which floors have NOT submitted balance scans. Create alerts."""
    d = target_date or date.today()
    missing = []

    for floor in FLOORS_REQUIRING_SCAN:
        exists = await conn.fetchval(
            "SELECT COUNT(*) FROM day_end_balance_scan WHERE floor_location = $1 AND scan_date = $2 AND entity = $3",
            floor, d, entity,
        )
        if not exists or exists == 0:
            missing.append(floor)

            # Check if alert already created today
            alert_exists = await conn.fetchval(
                """
                SELECT COUNT(*) FROM store_alert
                WHERE alert_type = 'balance_scan_missing' AND entity = $1
                  AND message ILIKE $2 AND DATE(created_at) = $3
                """,
                entity, f"%{floor}%", d,
            )
            if not alert_exists:
                await conn.execute(
                    """
                    INSERT INTO store_alert (alert_type, target_team, message, entity)
                    VALUES ('balance_scan_missing', 'stores', $1, $2)
                    """,
                    f"ALERT: Day-end balance scan NOT submitted for {floor}. Submit immediately.",
                    entity,
                )
                # Escalate to production
                await conn.execute(
                    """
                    INSERT INTO store_alert (alert_type, target_team, message, entity)
                    VALUES ('balance_scan_missing', 'production', $1, $2)
                    """,
                    f"ESCALATION: Balance scan missing for {floor}. Follow up with stores team.",
                    entity,
                )

    logger.info("Missing scan check: %d of %d floors missing", len(missing), len(FLOORS_REQUIRING_SCAN))
    return {
        "date": str(d),
        "total_floors": len(FLOORS_REQUIRING_SCAN),
        "submitted": len(FLOORS_REQUIRING_SCAN) - len(missing),
        "missing": missing,
        "alerts_created": len(missing) * 2,
    }
