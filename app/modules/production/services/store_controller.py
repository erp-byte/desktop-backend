"""Store Control: Material allocation approval/rejection for job card indents.

Flow:
  1. Job card created → store_allocation records created (pending)
  2. Store reviews pending allocations → decide_allocation()
     - approve: full qty approved, QR scan enabled
     - partial: approved_qty set, indent for remainder
     - reject: rejection reason logged, optional purchase indent raised
     - alternative_offered: off-grade suggested, awaits production acceptance
  3. QR scan gated on store_decision = approved/partial
  4. Floor stock verification for material already on production floor

That is the v1 flow (store_allocation, job_card). For v2 job cards the Stores
decision is the floor requisition (app/modules/floor_requisition): the pending
list and dashboard also carry raised requisitions (source "floor_requisition"),
and a decision on one issues or cancels it through requisition_service, so its
permission, place and state rules are the ones Floor Requisitions applies.
"""

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.webhooks import events

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
REQUISITION = "floor_requisition"
V1_SOURCE = "store_allocation"


async def _has_table(conn, name: str) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass($1::text) IS NOT NULL", name))


def _req_cols(alias: str = "fr") -> str:
    from app.modules.floor_requisition.services.requisition_service import COLS
    return ", ".join(f"{alias}.{c.strip()}" for c in COLS.split(","))


def _requisition_filters(*, entity=None, job_card_id=None, material=None, user=None,
                         status="raised") -> tuple[str, list]:
    """WHERE clause over floor_requisition fr JOIN job_card_v2 jc, limited to the
    caller's granted places as the Floor Requisitions list is."""
    where: list[str] = []
    args: list = []

    def add(sql: str, value) -> None:
        args.append(value)
        where.append(sql.format(f"${len(args)}"))

    if status:
        add("fr.status = {}", status)
    if user is not None:
        from app.modules.stock_take import place_scope
        granted_w, granted_f = place_scope.granted(user)
        if granted_w:
            add("fr.warehouse = ANY({})", granted_w)
        if granted_f:
            add("UPPER(fr.floor) = ANY({})", granted_f)
    if entity:
        add("LOWER(jc.entity) = LOWER({})", entity)
    if job_card_id:
        add("fr.job_card_id = {}", job_card_id)
    if material:
        add("fr.material_sku_name ILIKE {}", f"%{material}%")
    return (" AND ".join(where) or "TRUE"), args


def _pending_requisition_row(r, store_response=None) -> dict:
    """A raised floor requisition in the shape of a pending allocation row."""
    from app.modules.floor_requisition.services.requisition_service import row_out
    row = row_out(r)
    item_type = (row.get("item_type") or "").strip().lower() or None
    return {
        **row,
        "source": REQUISITION,
        "allocation_id": None,
        "indent_type": item_type,
        "reqd_qty": row["requested_qty"],
        "unit": row["requested_unit"],
        "decision": "pending",
        "created_at": row["raised_at"],
        "factory": row.get("factory") or row["warehouse"],
        "store_response": store_response,
        # v1 enrichment from inventory_batch / offgrade_inventory does not apply.
        "on_hand_kg": None,
        "floor_qty": None,
        "fifo_batches": [],
        "offgrade_options": [],
    }


async def _pending_requisitions(conn, *, entity, job_card_id, material, user,
                                limit: int, offset: int) -> tuple[int, list[dict]]:
    from app.modules.floor_requisition.services.requisition_service import store_responses_by_id
    where, args = _requisition_filters(entity=entity, job_card_id=job_card_id,
                                       material=material, user=user)
    base = "FROM floor_requisition fr JOIN job_card_v2 jc ON jc.job_card_id = fr.job_card_id"
    total = int(await conn.fetchval(f"SELECT COUNT(*) {base} WHERE {where}", *args) or 0)
    if limit <= 0 or offset >= total:
        return total, []
    n = len(args)
    rows = await conn.fetch(
        f"""
        SELECT {_req_cols()}, jc.job_card_number, jc.fg_sku_name, jc.customer_name,
               jc.batch_number, jc.process_name, jc.factory, jc.entity,
               jc.status AS job_card_status
        {base}
        WHERE {where}
        ORDER BY fr.raised_at ASC, fr.requisition_id
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args, limit, offset,
    )
    replies = await store_responses_by_id(conn, [r["requisition_id"] for r in rows])
    return total, [_pending_requisition_row(r, replies.get(r["requisition_id"])) for r in rows]


# ---------------------------------------------------------------------------
# Pending Allocations (Store Dashboard)
# ---------------------------------------------------------------------------

async def get_pending_allocations(conn, *, entity=None, job_card_id=None,
                                   material=None, page=1, page_size=50, user=None) -> dict:
    """List all indent lines awaiting store decision, enriched with inventory info.

    v1 store_allocation rows first (oldest first), then raised v2 floor
    requisitions (oldest first); one page runs across both."""
    offset = (page - 1) * page_size
    has_v1 = await _has_table(conn, "store_allocation") and await _has_table(conn, "job_card")
    v1_count = 0
    results = []
    if has_v1:
        v1_count, results = await _pending_v1(conn, entity=entity, job_card_id=job_card_id,
                                              material=material, page_size=page_size,
                                              offset=offset)
    v2_count = 0
    if await _has_table(conn, "floor_requisition"):
        v2_count, v2_rows = await _pending_requisitions(
            conn, entity=entity, job_card_id=job_card_id, material=material, user=user,
            limit=page_size - len(results), offset=max(0, offset - v1_count))
        results.extend(v2_rows)

    count = v1_count + v2_count
    return {
        "results": results,
        "pagination": {
            "page": page, "page_size": page_size,
            "total": count,
            "total_pages": (count + page_size - 1) // page_size if count else 0,
        },
    }


async def _pending_v1(conn, *, entity, job_card_id, material, page_size, offset) -> tuple[int, list]:
    """The v1 store_allocation rows awaiting a decision, enriched."""
    conditions = ["sa.decision = 'pending'"]
    params = []
    idx = 1

    if entity:
        conditions.append(f"sa.entity = ${idx}"); params.append(entity); idx += 1
    if job_card_id:
        conditions.append(f"sa.job_card_id = ${idx}"); params.append(job_card_id); idx += 1
    if material:
        conditions.append(f"sa.material_sku_name ILIKE ${idx}"); params.append(f"%{material}%"); idx += 1

    where = " AND ".join(conditions)

    count = await conn.fetchval(
        f"SELECT COUNT(*) FROM store_allocation sa WHERE {where}", *params,
    ) or 0
    if offset >= count:
        return count, []

    rows = await conn.fetch(
        f"""
        SELECT sa.*, jc.job_card_number, jc.fg_sku_name, jc.customer_name,
               jc.batch_number, jc.process_name, jc.floor, jc.factory
        FROM store_allocation sa
        JOIN job_card jc ON sa.job_card_id = jc.job_card_id
        WHERE {where}
        ORDER BY sa.created_at ASC
        LIMIT ${idx} OFFSET ${idx + 1}
        """,
        *params, page_size, offset,
    )

    results = []
    for r in rows:
        row = dict(r)
        # Enrich with inventory availability (single ledger: inventory_batch)
        ent = r['entity'] or entity
        inv = await conn.fetchrow(
            "SELECT COALESCE(SUM(current_qty_kg), 0) AS on_hand "
            "FROM inventory_batch WHERE sku_name ILIKE $1 AND entity = $2 "
            "AND status IN ('AVAILABLE','BLOCKED') AND current_qty_kg > 0",
            f"%{r['material_sku_name']}%", ent,
        )
        row['on_hand_kg'] = float(inv['on_hand']) if inv else 0.0

        # Floor stock (production_floor location)
        floor_inv = await conn.fetchrow(
            "SELECT COALESCE(SUM(current_qty_kg), 0) AS floor_qty "
            "FROM inventory_batch WHERE sku_name ILIKE $1 AND entity = $2 "
            "AND floor_id = 'production_floor' AND status = 'AVAILABLE' AND current_qty_kg > 0",
            f"%{r['material_sku_name']}%", ent,
        )
        row['floor_qty'] = float(floor_inv['floor_qty']) if floor_inv else 0.0

        # FIFO batches from inventory_batch
        fifo_batches = await conn.fetch("""
            SELECT batch_id, lot_number, inward_date, expiry_date,
                   current_qty_kg, warehouse_id, floor_id, status, ownership
            FROM inventory_batch
            WHERE sku_name ILIKE $1 AND entity = $2
              AND status = 'AVAILABLE' AND current_qty_kg > 0
            ORDER BY inward_date ASC, created_at ASC
            LIMIT 10
        """, f"%{r['material_sku_name']}%", r['entity'] or entity)
        row['fifo_batches'] = []
        for fb in fifo_batches:
            b = dict(fb)
            b['current_qty_kg'] = float(b['current_qty_kg']) if b['current_qty_kg'] else 0
            if b.get('inward_date'): b['inward_date'] = str(b['inward_date'])
            if b.get('expiry_date'): b['expiry_date'] = str(b['expiry_date'])
            row['fifo_batches'].append(b)

        # Off-grade alternatives
        offgrade = await conn.fetch(
            """
            SELECT oi.offgrade_id, oi.source_product, oi.category, oi.grade,
                   oi.available_qty_kg, oi.expiry_date,
                   orr.max_substitution_pct
            FROM offgrade_inventory oi
            JOIN offgrade_reuse_rule orr ON oi.item_group = orr.source_item_group
            WHERE oi.status = 'available' AND oi.entity = $1
              AND oi.available_qty_kg > 0
            LIMIT 5
            """,
            r['entity'] or entity,
        )
        row['offgrade_options'] = [dict(o) for o in offgrade]
        row['allocation_id'] = r['allocation_id']
        row['source'] = V1_SOURCE
        results.append(row)

    return count, results


# ---------------------------------------------------------------------------
# Store Dashboard Summary
# ---------------------------------------------------------------------------

async def get_store_dashboard(conn, entity: str, user=None) -> dict:
    """Aggregated store dashboard stats. The top-level counts add v2 floor
    requisitions to the v1 allocations: raised = pending, issued today =
    approved, cancelled today = rejected (whoever cancelled it). The
    requisition share is also under `floor_requisitions`."""

    today = date.today()

    pending = approved_today = rejected_today = 0
    if await _has_table(conn, "store_allocation"):
        pending = await conn.fetchval(
            "SELECT COUNT(*) FROM store_allocation WHERE decision = 'pending' AND entity = $1",
            entity,
        )
        approved_today = await conn.fetchval(
            "SELECT COUNT(*) FROM store_allocation WHERE decision IN ('approved', 'partial') "
            "AND decided_at::date = $1 AND entity = $2",
            today, entity,
        )
        rejected_today = await conn.fetchval(
            "SELECT COUNT(*) FROM store_allocation WHERE decision = 'rejected' "
            "AND decided_at::date = $1 AND entity = $2",
            today, entity,
        )
    indents_raised = await conn.fetchval(
        "SELECT COUNT(*) FROM purchase_indent WHERE indent_source = 'store_rejection' "
        "AND created_at::date = $1 AND entity = $2",
        today, entity,
    )

    fr = {"pending": 0, "issued_today": 0, "cancelled_today": 0}
    if await _has_table(conn, "floor_requisition"):
        where, args = _requisition_filters(entity=entity, user=user, status=None)
        n = len(args)
        row = await conn.fetchrow(
            f"""
            SELECT COUNT(*) FILTER (WHERE fr.status = 'raised') AS pending,
                   COUNT(*) FILTER (WHERE fr.issued_at IS NOT NULL
                                      AND (fr.issued_at AT TIME ZONE 'Asia/Kolkata')::date
                                          = ${n + 1}) AS issued_today,
                   COUNT(*) FILTER (WHERE fr.status = 'cancelled'
                                      AND (fr.cancelled_at AT TIME ZONE 'Asia/Kolkata')::date
                                          = ${n + 1}) AS cancelled_today
              FROM floor_requisition fr
              JOIN job_card_v2 jc ON jc.job_card_id = fr.job_card_id
             WHERE {where}
            """,
            *args, datetime.now(IST).date(),
        )
        if row:
            fr = {k: int(row[k] or 0) for k in fr}

    return {
        "pending": (pending or 0) + fr["pending"],
        "approved_today": (approved_today or 0) + fr["issued_today"],
        "rejected_today": (rejected_today or 0) + fr["cancelled_today"],
        "indents_raised_today": indents_raised or 0,
        "floor_requisitions": fr,
    }


# ---------------------------------------------------------------------------
# Decide Allocation (core)
# ---------------------------------------------------------------------------

def is_requisition_decision(d: dict) -> bool:
    return d.get('requisition_id') is not None


async def _decide_requisition(conn, user, d: dict) -> dict:
    """approved / partial -> issue the requisition (approved_qty, else the qty
    asked for); rejected -> cancel it with the reason. Through requisition_service,
    after the same permission Floor Requisitions' issue / cancel routes demand.
    Refusals raise RequisitionError (place scope: HTTPException 403)."""
    from app.modules.auth.services.permission_service import check_permission
    from app.modules.floor_requisition.services import requisition_service as req_svc

    rid = d['requisition_id']
    decision = (d.get('decision') or '').strip().lower()
    if decision in ('approved', 'partial'):
        action = 'issue'
    elif decision == 'rejected':
        action = 'cancel'
    else:
        raise req_svc.RequisitionError(
            400, "decision_invalid",
            f"A floor requisition can be approved, partial or rejected, not {decision or 'blank'}.",
            requisition_id=rid)
    if user is None or not await check_permission(
            conn, user.role_ids, user.is_admin, "production", "floor_requisitions", None, action,
            entity=user.entity or None):
        raise req_svc.RequisitionError(
            403, "forbidden", f"Permission denied: production/floor_requisitions/{action}",
            requisition_id=rid)

    if action == 'issue':
        qty = d.get('approved_qty')
        if qty is None:
            if decision == 'partial':
                raise req_svc.RequisitionError(400, "qty_required",
                                               "Give the quantity issued for a partial approval.",
                                               requisition_id=rid)
            qty = await conn.fetchval(
                "SELECT requested_qty FROM floor_requisition WHERE requisition_id = $1", rid)
            if qty is None:
                raise req_svc._not_found(rid)
        row = await req_svc.issue_requisition(conn, user, rid, issued_qty=qty,
                                              issue_note=d.get('note'))
    else:
        reason = " - ".join(t.strip() for t in (d.get('rejection_reason'), d.get('rejection_detail'))
                            if t and t.strip())
        row = await req_svc.cancel_requisition(conn, user, rid, reason=reason)
    return {"source": REQUISITION, "requisition_id": rid, "decision": decision,
            "requisition": row}


async def decide_allocation(conn, decisions: list[dict], decided_by: str,
                             entity: str, user=None) -> dict:
    """Process store decisions for one or more allocation records. A decision
    carrying requisition_id is on a v2 floor requisition (_decide_requisition)."""

    processed = 0
    indents_raised = 0
    requisitions = []

    for d in decisions:
        if is_requisition_decision(d):
            requisitions.append(await _decide_requisition(conn, user, d))
            processed += 1
            continue
        alloc_id = d['allocation_id']
        decision = d['decision']  # approved, rejected, partial

        alloc = await conn.fetchrow(
            "SELECT * FROM store_allocation WHERE allocation_id = $1", alloc_id,
        )
        if not alloc:
            continue

        approved_qty = d.get('approved_qty', float(alloc['reqd_qty']) if decision == 'approved' else 0)
        rejected_qty = d.get('rejected_qty', 0)
        if decision == 'approved':
            approved_qty = float(alloc['reqd_qty'])
            rejected_qty = 0
        elif decision == 'rejected':
            approved_qty = 0
            rejected_qty = float(alloc['reqd_qty'])
        elif decision == 'partial':
            rejected_qty = float(alloc['reqd_qty']) - approved_qty

        # Update store_allocation record
        await conn.execute(
            """
            UPDATE store_allocation SET
                decision = $2, approved_qty = $3, rejected_qty = $4,
                rejection_reason = $5, rejection_detail = $6,
                reserved_for_customer = $7,
                quality_grade_available = $8, quality_grade_required = $9,
                expiry_date = $10,
                decided_by = $11, decided_at = NOW()
            WHERE allocation_id = $1
            """,
            alloc_id, decision, approved_qty, rejected_qty,
            d.get('rejection_reason'), d.get('rejection_detail'),
            d.get('reserved_for_customer'),
            d.get('quality_grade_available'), d.get('quality_grade_required'),
            d.get('expiry_date'),
            decided_by,
        )

        # Update the indent table (rm or pm)
        indent_table = 'job_card_rm_indent' if alloc['indent_type'] == 'rm' else 'job_card_pm_indent'
        indent_pk = 'rm_indent_id' if alloc['indent_type'] == 'rm' else 'pm_indent_id'
        await conn.execute(
            f"""
            UPDATE {indent_table} SET
                store_decision = $2, store_approved_qty = $3,
                store_decided_by = $4, store_decided_at = NOW()
            WHERE {indent_pk} = $1
            """,
            alloc['indent_id'], decision, approved_qty, decided_by,
        )

        # Sync status on job_card_rm_indent / job_card_pm_indent to reflect store decision
        if decision == 'approved':
            new_indent_status = 'store_allocated'
        elif decision == 'rejected':
            new_indent_status = 'store_rejected'
        else:  # partial
            new_indent_status = 'partial_allocated'

        await conn.execute(
            f"UPDATE {indent_table} SET status = $1 WHERE {indent_pk} = $2",
            new_indent_status, alloc['indent_id'],
        )

        # Raise purchase indent if requested on rejection/partial
        if d.get('raise_purchase_indent') and rejected_qty > 0:
            indent_id = await _raise_store_rejection_indent(
                conn, alloc, rejected_qty, decided_by, entity,
            )
            await conn.execute(
                "UPDATE store_allocation SET purchase_indent_id = $1 WHERE allocation_id = $2",
                indent_id, alloc_id,
            )
            indents_raised += 1

        # Create alert for production
        alert_type = f"allocation_{decision}"
        await conn.execute(
            """
            INSERT INTO store_alert (alert_type, target_team, message, related_id, related_type, entity)
            VALUES ($1, 'production', $2, $3, 'job_card', $4)
            """,
            alert_type,
            f"Store {decision}: {alloc['material_sku_name']} — {approved_qty} kg approved"
            + (f", {rejected_qty} kg rejected ({d.get('rejection_reason', '')})" if rejected_qty else ""),
            alloc['job_card_id'], entity,
        )

        await events.store_alert_created(entity, allocation_id=alloc['allocation_id'], decision=decision, material=alloc['material_sku_name'], approved_qty=float(approved_qty))

        processed += 1

    # Update job card store_allocation_status (aggregate of all its allocations)
    v1_decisions = [d for d in decisions if not is_requisition_decision(d)]
    if v1_decisions:
        jc_ids = list({d.get('_job_card_id') or (await conn.fetchval(
            "SELECT job_card_id FROM store_allocation WHERE allocation_id = $1",
            d['allocation_id'],
        )) for d in v1_decisions})
        for jc_id in jc_ids:
            if jc_id:
                await _update_jc_allocation_status(conn, jc_id)

    return {"processed": processed, "indents_raised": indents_raised,
            "requisitions": requisitions}


async def _update_jc_allocation_status(conn, job_card_id: int):
    """Recompute job card store_allocation_status from its allocation records."""
    rows = await conn.fetch(
        "SELECT decision FROM store_allocation WHERE job_card_id = $1", job_card_id,
    )
    if not rows:
        return
    decisions = [r['decision'] for r in rows]
    if all(d == 'approved' for d in decisions):
        status = 'approved'
    elif all(d == 'rejected' for d in decisions):
        status = 'rejected'
    elif any(d == 'pending' for d in decisions):
        status = 'pending'
    else:
        status = 'partial'

    await conn.execute(
        "UPDATE job_card SET store_allocation_status = $1 WHERE job_card_id = $2",
        status, job_card_id,
    )


async def _raise_store_rejection_indent(conn, alloc, rejected_qty, decided_by, entity):
    """Create a purchase indent from store rejection."""
    today_str = date.today().strftime('%Y%m%d')
    seq = await conn.fetchval(
        "SELECT COUNT(*) + 1 FROM purchase_indent WHERE indent_number LIKE $1",
        f"IND-{today_str}-%",
    )
    indent_number = f"IND-{today_str}-{seq:03d}"

    # Get deadline from job card's fulfillment
    deadline = await conn.fetchval(
        """
        SELECT MIN(sf.delivery_deadline)
        FROM so_fulfillment sf
        JOIN production_order po ON sf.fg_sku_name = po.fg_sku_name AND sf.customer_name = po.customer_name
        JOIN job_card jc ON jc.prod_order_id = po.prod_order_id
        WHERE jc.job_card_id = $1
        """,
        alloc['job_card_id'],
    )

    indent_id = await conn.fetchval(
        """
        INSERT INTO purchase_indent (
            indent_number, material_sku_name, required_qty_kg, required_by_date,
            priority, status, entity, indent_source, store_allocation_id, job_card_id
        ) VALUES ($1, $2, $3, $4, 3, 'raised', $5, 'store_rejection', $6, $7)
        RETURNING indent_id
        """,
        indent_number, alloc['material_sku_name'], rejected_qty,
        deadline or date.today(), entity, alloc['allocation_id'], alloc['job_card_id'],
    )

    # Alert purchase team
    await conn.execute(
        """
        INSERT INTO store_alert (alert_type, target_team, message, related_id, related_type, entity)
        VALUES ('store_rejection_indent', 'purchase', $1, $2, 'job_card', $3)
        """,
        f"Purchase indent {indent_number} raised: {alloc['material_sku_name']} {rejected_qty} kg "
        f"(Store rejected — {alloc.get('rejection_reason', 'unspecified')})",
        alloc['job_card_id'], entity,
    )

    return indent_id


# ---------------------------------------------------------------------------
# Floor Stock Verification
# ---------------------------------------------------------------------------

async def verify_floor_stock(conn, job_card_id: int, verifications: list[dict],
                              verified_by: str, entity: str) -> dict:
    """Store verifies material already on production floor."""

    verified = 0
    for v in verifications:
        alloc = await conn.fetchrow(
            "SELECT * FROM store_allocation WHERE allocation_id = $1 AND job_card_id = $2",
            v['allocation_id'], job_card_id,
        )
        if not alloc:
            continue

        verified_qty = v.get('verified_qty', 0)
        decision = 'approved' if verified_qty >= float(alloc['reqd_qty']) else 'partial'

        await conn.execute(
            """
            UPDATE store_allocation SET
                floor_stock_verified = TRUE, floor_stock_qty = $2,
                decision = $3, approved_qty = $4,
                source_location = 'production_floor',
                decided_by = $5, decided_at = NOW()
            WHERE allocation_id = $1
            """,
            v['allocation_id'], verified_qty, decision, verified_qty, verified_by,
        )

        # Update indent table
        indent_table = 'job_card_rm_indent' if alloc['indent_type'] == 'rm' else 'job_card_pm_indent'
        indent_pk = 'rm_indent_id' if alloc['indent_type'] == 'rm' else 'pm_indent_id'
        await conn.execute(
            f"UPDATE {indent_table} SET store_decision = $2, store_approved_qty = $3, "
            f"store_decided_by = $4, store_decided_at = NOW(), source_location = 'production_floor' "
            f"WHERE {indent_pk} = $1",
            alloc['indent_id'], decision, verified_qty, verified_by,
        )
        verified += 1

    await _update_jc_allocation_status(conn, job_card_id)
    return {"verified": verified}


# ---------------------------------------------------------------------------
# Suggest Alternative (off-grade)
# ---------------------------------------------------------------------------

async def suggest_alternative(conn, allocation_id: int, offgrade_id: int,
                               qty: float, suggested_by: str, entity: str) -> dict:
    """Store suggests off-grade alternative for a material."""

    alloc = await conn.fetchrow(
        "SELECT * FROM store_allocation WHERE allocation_id = $1", allocation_id,
    )
    if not alloc:
        return {"error": "not_found"}

    offgrade = await conn.fetchrow(
        "SELECT * FROM offgrade_inventory WHERE offgrade_id = $1 AND status = 'available'",
        offgrade_id,
    )
    if not offgrade:
        return {"error": "offgrade_not_found"}

    await conn.execute(
        """
        UPDATE store_allocation SET
            decision = 'alternative_offered',
            suggested_alternative_id = $2, suggested_alternative_qty = $3,
            decided_by = $4, decided_at = NOW()
        WHERE allocation_id = $1
        """,
        allocation_id, offgrade_id, qty, suggested_by,
    )

    # Alert production
    await conn.execute(
        """
        INSERT INTO store_alert (alert_type, target_team, message, related_id, related_type, entity)
        VALUES ('alternative_offered', 'production', $1, $2, 'job_card', $3)
        """,
        f"Store suggests alternative for {alloc['material_sku_name']}: "
        f"{offgrade['source_product']} grade {offgrade['grade']} ({qty} kg)",
        alloc['job_card_id'], entity,
    )

    return {"allocation_id": allocation_id, "decision": "alternative_offered"}


# ---------------------------------------------------------------------------
# Get Allocation Summary for a Job Card
# ---------------------------------------------------------------------------

async def get_allocation_summary(conn, job_card_id: int) -> dict:
    """Full allocation state for a job card."""

    rows = await conn.fetch(
        """
        SELECT sa.*, pi.indent_number AS purchase_indent_number
        FROM store_allocation sa
        LEFT JOIN purchase_indent pi ON sa.purchase_indent_id = pi.indent_id
        WHERE sa.job_card_id = $1
        ORDER BY sa.indent_type, sa.created_at
        """,
        job_card_id,
    )

    allocations = []
    for r in rows:
        a = dict(r)
        # Convert decimals
        for f in ('reqd_qty', 'approved_qty', 'rejected_qty', 'floor_stock_qty', 'suggested_alternative_qty'):
            if a.get(f) is not None:
                a[f] = float(a[f])
        allocations.append(a)

    return {"job_card_id": job_card_id, "allocations": allocations}


# ---------------------------------------------------------------------------
# What Stores has given a v2 job card
# ---------------------------------------------------------------------------

_V2_INDENTS_SQL = """
    SELECT 'rm' AS indent_type, rm_indent_id AS indent_id, material_sku_name, uom,
           reqd_qty, gross_qty, issued_qty, status
      FROM job_card_rm_indent_v2 WHERE job_card_id = $1
    UNION ALL
    SELECT 'pm', pm_indent_id, material_sku_name, uom, reqd_qty, gross_qty, issued_qty, status
      FROM job_card_pm_indent_v2 WHERE job_card_id = $1
     ORDER BY 1 DESC, 2
"""


def _num_or_none(v):
    return float(v) if v is not None else None


async def get_job_card_v2_allocations(conn, job_card_id: int) -> dict | None:
    """A v2 card's floor requisitions (one `allocations` entry each, newest
    first) with the boxes Stores sent on each, plus its RM / PM indent lines.
    None when the card does not exist or is deleted."""
    jc = await conn.fetchrow(
        "SELECT job_card_id, job_card_number FROM job_card_v2 "
        "WHERE job_card_id = $1 AND deleted_at IS NULL",
        job_card_id,
    )
    if not jc:
        return None

    allocations: list[dict] = []
    if await _has_table(conn, "floor_requisition"):
        from app.modules.floor_requisition.services.requisition_service import row_out
        rows = await conn.fetch(
            f"SELECT {_req_cols()} FROM floor_requisition fr "
            "WHERE fr.job_card_id = $1 ORDER BY fr.raised_at DESC, fr.requisition_id DESC",
            job_card_id,
        )
        boxes: dict[int, list] = {}
        ids = [r["requisition_id"] for r in rows]
        if ids and await _has_table(conn, "floor_requisition_box"):
            from app.modules.floor_requisition.services.box_service import BOX_COLS
            for b in await conn.fetch(
                    f"SELECT {BOX_COLS} FROM floor_requisition_box "
                    "WHERE requisition_id = ANY($1::bigint[]) "
                    "ORDER BY requisition_id, recorded_at, box_number NULLS LAST, box_code",
                    ids):
                boxes.setdefault(b["requisition_id"], []).append(b)
        for r in rows:
            req = row_out(r)
            sent = [_box_row(b, req["material_sku_name"]) for b in boxes.get(r["requisition_id"], [])]
            allocations.append({
                **req,
                "source": REQUISITION,
                "boxes": sent,
                "box_totals": {
                    "boxes": len(sent),
                    "net_weight": round(sum(b["net_weight"] or 0 for b in sent), 3),
                    "gross_weight": round(sum(b["gross_weight"] or 0 for b in sent), 3),
                },
            })

    indents = [
        {"indent_type": r["indent_type"], "indent_id": r["indent_id"],
         "material_sku_name": r["material_sku_name"], "uom": r["uom"],
         "reqd_qty": _num_or_none(r["reqd_qty"]), "gross_qty": _num_or_none(r["gross_qty"]),
         "issued_qty": _num_or_none(r["issued_qty"]), "status": r["status"]}
        for r in await conn.fetch(_V2_INDENTS_SQL, job_card_id)
    ]
    return {"job_card_id": job_card_id, "job_card_number": jc["job_card_number"],
            "allocations": allocations, "indents": indents}


def _box_row(b, article: str) -> dict:
    from app.modules.floor_requisition.services.box_service import box_out
    return box_out(b, article)


# ---------------------------------------------------------------------------
# Create Pending Allocations (called from job_card_engine)
# ---------------------------------------------------------------------------

async def create_pending_allocations(conn, job_card_id: int, entity: str):
    """Create store_allocation records for all indent lines of a job card."""

    jc = await conn.fetchrow(
        "SELECT job_card_id FROM job_card WHERE job_card_id = $1", job_card_id,
    )
    if not jc:
        return

    # RM indents
    rm_rows = await conn.fetch(
        "SELECT rm_indent_id, material_sku_name, gross_qty FROM job_card_rm_indent WHERE job_card_id = $1",
        job_card_id,
    )
    for r in rm_rows:
        await conn.execute(
            """
            INSERT INTO store_allocation (job_card_id, indent_type, indent_id, material_sku_name, reqd_qty, entity)
            VALUES ($1, 'rm', $2, $3, $4, $5)
            ON CONFLICT DO NOTHING
            """,
            job_card_id, r['rm_indent_id'], r['material_sku_name'],
            float(r['gross_qty'] or 0), entity,
        )

    # PM indents
    pm_rows = await conn.fetch(
        "SELECT pm_indent_id, material_sku_name, gross_qty FROM job_card_pm_indent WHERE job_card_id = $1",
        job_card_id,
    )
    for r in pm_rows:
        await conn.execute(
            """
            INSERT INTO store_allocation (job_card_id, indent_type, indent_id, material_sku_name, reqd_qty, entity)
            VALUES ($1, 'pm', $2, $3, $4, $5)
            ON CONFLICT DO NOTHING
            """,
            job_card_id, r['pm_indent_id'], r['material_sku_name'],
            float(r['gross_qty'] or 0), entity,
        )

    # Fire alert to stores
    await conn.execute(
        """
        INSERT INTO store_alert (alert_type, target_team, message, related_id, related_type, entity)
        VALUES ('allocation_request', 'stores', 'New job card requires material allocation', $1, 'job_card', $2)
        """,
        job_card_id, entity,
    )
