"""Production Planning v2 — manual workflow.

Scope:
  * create_plan         — insert header + lines, snapshot steps from BOM
  * list_plans          — paginated list
  * get_plan            — full nested plan (header + lines + ordered steps)
  * update_plan         — edit header (dates, type, status)
  * approve_plan        — stamp approved_by/at, set status
  * cancel_plan         — set status='cancelled'
  * reorder_steps       — re-sequence steps on one plan line
  * update_step         — edit floor / notes / std_time_min / loss_pct
  * add_step            — append a custom step
  * delete_step         — remove + resequence

Targets:
  production_plan_v2 + production_plan_line_v2 (created in 009)
  production_plan_step_v2                       (created in 012)

There is NO machine reference at this layer. Per-step `floor` is free-text.
"""

import json
import logging
from datetime import date, datetime
from decimal import Decimal

from app.core.helpers import insert_with_pk_retry, new_short_time_id  # noqa: F401
from app.core.warehouse_scope import WAREHOUSE_NORM_ANY_SQL, WAREHOUSE_NORM_SQL
from app.modules.production.services import process_rules
from app.modules.production.services import job_card_v2, projection_orders, so_reservation
from app.modules.production.services.job_card_v2 import (
    _resolve_sfg_seam_code,
    is_packing_stage,
)

logger = logging.getLogger(__name__)


def order_steps_packing_last(steps, *, stage_of=None):
    """Return ``steps`` reordered so packing/packaging stages come last,
    preserving the relative order of every other step (a stable partition).

    Domain invariant: packaging is the terminal production stage. A route
    snapshotted with packaging earlier — observed as {Packaging, Sorting} on a
    real plan line — locks the JC chain backwards (step 1 unlocks first), so
    the floor is told to pack before it sorts. This normalizes that without
    imposing a full canonical order on the middle stages: sorting / roasting /
    flavouring keep whatever sequence they were given.

    ``stage_of`` extracts the stage string from each element; it defaults to
    dict-style ``stage`` then ``process_name`` (matching create_plan's own
    stage-derive fallback). create_plan passes an explicit extractor for
    asyncpg Records, which are subscriptable but not ``.get``-able.
    """
    if stage_of is None:
        stage_of = lambda s: (s.get("stage") or s.get("process_name"))
    non_pack = [s for s in steps if not is_packing_stage(stage_of(s))]
    pack     = [s for s in steps if is_packing_stage(stage_of(s))]
    return non_pack + pack


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------

def _serialize_row(row) -> dict:
    """Coerce asyncpg Record to JSON-safe values (Decimal→float, date→ISO)."""
    out = {}
    for k, v in dict(row).items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, (date, datetime)):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _parse_date(v):
    """Coerce a date payload value (string 'YYYY-MM-DD' or date object) to a
    Python `date`. Returns None for None/empty/invalid so asyncpg writes NULL.
    """
    if v is None or v == '':
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, str):
        try:
            return datetime.strptime(v[:10], '%Y-%m-%d').date()
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# Plan CRUD
# ---------------------------------------------------------------------------

async def create_plan(conn, payload: dict) -> dict:
    """Create a plan header, its lines, and snapshot steps from bom_process_route.

    payload shape:
        {
          "entity": "cfpl",
          "warehouse": "W-202",
          "plan_type": "daily",
          "plan_date": "2026-05-22",
          "date_from": "2026-05-22",
          "date_to":   "2026-05-22",
          "lines": [
            {
              "fg_sku_name": "...",
              "customer_name": "...",
              "bom_id": 123,
              "planned_qty_kg": 500.0,
              "planned_qty_units": 18000,
              "shift": "A",                                   # optional
              "area": "...",                                  # optional
              "estimated_hours": 4.0,                          # optional
              "linked_so_fulfillment_ids": [87234561],
              # or, for a line made against a projection (no SO ids):
              # "projection_id": 41000001, "linked_so_fulfillment_ids": [],
              "steps": [                                      # optional override
                {"process_name": "...", "stage": "...", "floor": "...",
                 "std_time_min": 10, "loss_pct": 0.5, "notes": "..."},
                ...
              ]
            }
          ]
        }

    If `steps` is omitted for a line, the service snapshots them from
    bom_process_route ordered by step_number. floor is left NULL unless
    the caller supplies it explicitly.
    """
    entity        = payload['entity']
    warehouse     = payload['warehouse']
    plan_type     = payload.get('plan_type', 'daily')
    plan_date     = _parse_date(payload['plan_date'])
    date_from     = _parse_date(payload.get('date_from')) or plan_date
    date_to       = _parse_date(payload.get('date_to'))   or plan_date
    created_by    = payload.get('created_by')
    lines         = payload.get('lines', [])

    if not lines:
        return {"error": "no_lines", "message": "At least one plan line is required"}

    # plan_id is app-supplied since migration 016 — 8-digit time-based id
    # (same pattern as so_fulfillment_v2.so_fulfillment_id). PK retry handles
    # the rare clock collision (two creates in the same millisecond burst).
    async def _insert_plan_header():
        candidate = new_short_time_id()
        return await conn.fetchval(
            """
            INSERT INTO production_plan_v2 (
                plan_id, entity, warehouse, plan_type, plan_date, date_from, date_to,
                status, revision_number, created_by
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, 'draft', 0, $8)
            RETURNING plan_id
            """,
            candidate, entity, warehouse, plan_type, plan_date, date_from, date_to,
            created_by,
        )
    plan_id = await insert_with_pk_retry(conn, _insert_plan_header)

    line_ids: list[int] = []
    for ln in lines:
        # A line made against a projection (projection_orders): its kg comes
        # off the projection, so it is checked (and the projection locked)
        # first; it reserves nothing on SO rows until Link SO.
        refusal = await projection_orders.check_new_line(conn, ln)
        if refusal:
            return refusal
        bom_id = ln.get('bom_id')
        if not bom_id:
            # Derive bom_id from fg_sku_name + active master. Avoids forcing
            # the frontend to look it up before POSTing.
            bom = await conn.fetchrow(
                """
                SELECT bom_id FROM bom_header
                WHERE fg_sku_name ILIKE $1 AND is_active = TRUE
                ORDER BY version DESC LIMIT 1
                """,
                ln.get('fg_sku_name', ''),
            )
            if not bom:
                return {
                    "error": "no_bom",
                    "message": f"No active BOM found for fg_sku_name='{ln.get('fg_sku_name')}'",
                }
            bom_id = bom['bom_id']
        async def _insert_line(_bom_id=bom_id, _ln=ln):
            # projection_id is named only on a projection line (checked by
            # check_new_line above), so an SO line saves without migration 167.
            pid = int(_ln['projection_id']) if _ln.get('projection_id') not in (None, '') else None
            pcol, pval = (", projection_id", ", $13") if pid is not None else ("", "")
            return await conn.fetchval(
                f"""
                INSERT INTO production_plan_line_v2 (
                    plan_line_id,
                    plan_id, fg_sku_name, customer_name, bom_id,
                    planned_qty_kg, planned_qty_units, area, deadline_date,
                    shift, estimated_hours, linked_so_fulfillment_ids, status{pcol}
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, 'planned'{pval})
                RETURNING plan_line_id
                """,
                new_short_time_id(),
                plan_id, _ln['fg_sku_name'], _ln.get('customer_name'), _bom_id,
                _ln['planned_qty_kg'], _ln['planned_qty_units'],
                _ln.get('area'), _parse_date(_ln.get('deadline_date')),
                _ln.get('shift'), _ln.get('estimated_hours'),
                _ln.get('linked_so_fulfillment_ids') or [],
                *([pid] if pid is not None else []),
            )
        plan_line_id = await insert_with_pk_retry(conn, _insert_line)
        line_ids.append(plan_line_id)

        # Snapshot steps — use caller-supplied list if present, else copy
        # from bom_process_route. Order is preserved as given / step_number,
        # then normalized so packing is terminal (see order_steps_packing_last:
        # guards against a {Packaging, Sorting} route that would lock the chain
        # backwards). step_order is (re)assigned from the normalized position.
        custom_steps = ln.get('steps')
        if custom_steps:
            ordered = order_steps_packing_last(custom_steps)
            if ordered != list(custom_steps):
                logger.warning(
                    "create_plan: reordered packing-last for line sku=%r "
                    "(client sent steps out of order)", ln.get('fg_sku_name'),
                )
            step_rows = [
                (i + 1,
                 s['process_name'],
                 s.get('stage'),
                 s.get('floor'),
                 s.get('std_time_min'),
                 s.get('loss_pct'),
                 s.get('notes'))
                for i, s in enumerate(ordered)
            ]
        else:
            bom_steps = await conn.fetch(
                """
                SELECT step_number, process_name, stage, std_time_min, loss_pct
                FROM bom_process_route
                WHERE bom_id = $1
                ORDER BY step_number
                """,
                bom_id,
            )
            ordered = order_steps_packing_last(
                bom_steps, stage_of=lambda s: (s['stage'] or s['process_name']),
            )
            if ordered != list(bom_steps):
                logger.warning(
                    "create_plan: reordered packing-last for line sku=%r "
                    "(bom_process_route bom_id=%s has packing not last)",
                    ln.get('fg_sku_name'), bom_id,
                )
            step_rows = [
                (i + 1,
                 s['process_name'],
                 s['stage'],
                 None,                # floor — user fills in
                 s['std_time_min'],
                 s['loss_pct'],
                 None)
                for i, s in enumerate(ordered)
            ]

        for order, name, stage, floor, std_t, loss, notes in step_rows:
            async def _insert_step(
                _plan_line_id=plan_line_id, _order=order, _name=name, _stage=stage,
                _floor=floor, _std_t=std_t, _loss=loss, _notes=notes,
            ):
                return await conn.execute(
                    """
                    INSERT INTO production_plan_step_v2 (
                        step_id,
                        plan_line_id, step_order, process_name, stage,
                        floor, std_time_min, loss_pct, notes
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    """,
                    new_short_time_id(),
                    _plan_line_id, _order, _name, _stage, _floor, _std_t, _loss, _notes,
                )
            await insert_with_pk_retry(conn, _insert_step)

        # ── Reserve the line's qty on its linked so_fulfillment_v2 rows ────
        # pending_qty_kg / pending_qty_units on the fulfillment auto-decrement
        # (GENERATED ALWAYS columns). Over-allocating raises OverAllocation (a
        # ValueError): the router's transaction rolls the whole create back and
        # answers 400 over_allocation. A line tied to several rows fills them in
        # turn instead of taking its whole qty on each (so_reservation).
        await so_reservation.reserve(
            conn, ln.get('linked_so_fulfillment_ids') or [],
            kg=ln.get('planned_qty_kg', 0), units=ln.get('planned_qty_units', 0),
        )

    logger.info("Plan v2 created: plan_id=%d with %d line(s)", plan_id, len(line_ids))
    return {"plan_id": plan_id, "plan_line_ids": line_ids}


async def create_bom(conn, payload: dict) -> dict:
    """Create a master BOM for one FG SKU, superseding any active one.

    Powers the plan-builder card's inline "Add BOM" so plan creation can then
    resolve the SKU (bom_header WHERE fg_sku_name ILIKE + is_active). Returns
    ``{bom_id, fg_sku_name, lines_count}`` or an ``{error, message}`` envelope
    (the caller maps that to HTTP 400). MUST run inside an outer transaction.
    """
    fg_sku_name = (payload.get("fg_sku_name") or "").strip()
    entity = payload.get("entity")
    lines = payload.get("lines") or []
    if not fg_sku_name:
        return {"error": "no_sku", "message": "fg_sku_name is required"}
    if not lines:
        return {"error": "no_lines", "message": "At least one BOM line is required"}
    for i, ln in enumerate(lines, start=1):
        if ln.get("item_type") not in ("rm", "pm"):
            return {"error": "bad_item_type", "message": f"Line {i}: item_type must be 'rm' or 'pm'"}
        if not (float(ln.get("quantity_per_unit") or 0) > 0):
            return {"error": "bad_qty", "message": f"Line {i}: quantity_per_unit must be > 0"}

    # 1. Supersede any currently-active master for this SKU. Deactivate BY NAME
    #    (not name+entity) because create_plan's lookup and the detail path both
    #    key on `fg_sku_name ILIKE $1 AND is_active=TRUE ORDER BY version DESC` with
    #    NO entity filter — so exactly one active header per name must remain.
    await conn.execute(
        "UPDATE bom_header SET is_active = FALSE "
        "WHERE fg_sku_name ILIKE $1 AND is_active = TRUE",
        fg_sku_name,
    )
    # 2. Next version in this SKU lineage (global max + 1).
    next_version = await conn.fetchval(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM bom_header WHERE fg_sku_name ILIKE $1",
        fg_sku_name,
    )
    # 3. Insert the new active header (bom_id SERIAL — the DB assigns it).
    bom_id = await conn.fetchval(
        """
        INSERT INTO bom_header
            (fg_sku_name, customer_name, pack_size_kg, version, is_active, entity, effective_from)
        VALUES ($1, $2, $3, $4, TRUE, $5, CURRENT_DATE)
        RETURNING bom_id
        """,
        fg_sku_name, payload.get("customer_name"), payload.get("pack_size_kg"),
        next_version, entity,
    )
    # 4. Insert lines 1..N (UNIQUE(bom_id, line_number)).
    for i, ln in enumerate(lines, start=1):
        await conn.execute(
            """
            INSERT INTO bom_line
                (bom_id, line_number, material_sku_name, item_type, quantity_per_unit, uom, loss_pct)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            bom_id, i, ln["material_sku_name"], ln["item_type"],
            ln["quantity_per_unit"], ln.get("uom"), ln.get("loss_pct") or 0,
        )
    logger.info(
        "BOM master created: bom_id=%s sku=%r entity=%s version=%s lines=%d",
        bom_id, fg_sku_name, entity, next_version, len(lines),
    )
    return {"bom_id": bom_id, "fg_sku_name": fg_sku_name, "lines_count": len(lines)}


async def get_plan(conn, plan_id: int) -> dict | None:
    """Full nested plan: header + lines + ordered steps."""
    header = await conn.fetchrow(
        "SELECT * FROM production_plan_v2 WHERE plan_id = $1",
        plan_id,
    )
    if not header:
        return None

    line_rows = await conn.fetch(
        """
        SELECT l.*,
               -- Head cards only (one per chain) — a partial line can be
               -- carded across several chains; this counts the cards the
               -- operator actually created, matching lines_summary.
               (SELECT COUNT(*) FROM job_card_v2 j
                 WHERE j.plan_line_id = l.plan_line_id
                   AND j.prev_job_card_id IS NULL
                   AND j.deleted_at IS NULL) AS job_card_count,
               -- A live card in a merged process run (steps_locked below).
               EXISTS (SELECT 1 FROM job_card_v2 j
                        WHERE j.plan_line_id = l.plan_line_id
                          AND j.deleted_at IS NULL
                          AND j.process_group_id IS NOT NULL) AS in_merged_run
        FROM production_plan_line_v2 l
        WHERE l.plan_id = $1
        ORDER BY l.plan_line_id ASC
        """,
        plan_id,
    )
    line_ids = [r['plan_line_id'] for r in line_rows]

    steps_by_line: dict[int, list[dict]] = {i: [] for i in line_ids}
    if line_ids:
        # `carded`: the step has job cards that move with it when its floor
        # changes (locked / unlocked, the cards _sync_jc_attrs_from_step updates);
        # `card_floors`: the floors those cards are on, which can differ from
        # the step's own. PUT /plans-v2/steps/{id} checks every floor they leave
        # plus the new one (router._STEP_FACTORY_SQL), so Plan Detail checks
        # the same before its first request.
        step_rows = await conn.fetch(
            """
            SELECT s.*,
                   EXISTS (SELECT 1 FROM job_card_v2 j
                           WHERE  j.plan_step_id = s.step_id AND j.deleted_at IS NULL
                             AND  j.status IN ('locked', 'unlocked')) AS carded,
                   ARRAY(SELECT DISTINCT j.floor FROM job_card_v2 j
                         WHERE  j.plan_step_id = s.step_id AND j.deleted_at IS NULL
                           AND  j.status IN ('locked', 'unlocked')) AS card_floors
            FROM production_plan_step_v2 s
            WHERE s.plan_line_id = ANY($1)
            ORDER BY s.plan_line_id, s.step_order
            """,
            line_ids,
        )
        for s in step_rows:
            steps_by_line.setdefault(s['plan_line_id'], []).append(_serialize_row(s))

    lines = []
    for r in line_rows:
        d = _serialize_row(r)
        # `steps_locked`: the step routes' 409 steps_locked_by_cards for this
        # line's live cards (_steps_locked_refusal), or None — so Plan Detail
        # refuses an add / move / delete before it sends any step change.
        locked = _steps_locked_by(merged_run=bool(d.pop('in_merged_run')),
                                  heads=int(r['job_card_count'] or 0))
        d['steps_locked'] = (None if locked is None
                             else {"reason": locked["reason"], "message": locked["message"]})
        d['steps'] = steps_by_line.get(r['plan_line_id'], [])
        lines.append(d)

    # Flatten so frontend reads plan fields at top level (matches v1 shape)
    # and per-line `steps` array is the new v2 enrichment.
    return {**_serialize_row(header), "lines": lines}


async def list_plans(conn, *, entity=None, warehouse=None, plan_type=None,
                      status=None, date_from=None, date_to=None,
                      search=None,
                      page=1, page_size=50,
                      user_scope_warehouses: list[str] | None = None) -> dict:
    """Paginated plan list with simple filters.

    `user_scope_warehouses` is the caller's user-level factory lock. When
    non-None and non-empty, restricts results to those warehouses regardless
    of the `warehouse` arg. Admins should pass None to bypass the lock.

    `search` is a case-insensitive substring match across plan_name,
    warehouse, plan_id (as text), and JOIN-side fg_sku_name + customer_name
    (so operators searching for "Pista" or "ALIGN" find every matching
    plan).
    """
    conditions: list[str] = []
    params: list = []
    idx = 1

    if entity:
        conditions.append(f"p.entity = ${idx}"); params.append(entity); idx += 1
    if warehouse:
        # Tolerant match — see app.core.warehouse_scope.
        conditions.append(
            f"{WAREHOUSE_NORM_SQL('p.warehouse')} = {WAREHOUSE_NORM_SQL(f'${idx}')}"
        )
        params.append(warehouse); idx += 1
    elif user_scope_warehouses:
        # Implicit lock filter — no explicit `warehouse` arg, but the caller
        # is restricted at the user level. Use ANY($) so we get the full
        # union of their assigned warehouses, not just one.
        conditions.append(WAREHOUSE_NORM_ANY_SQL("p.warehouse", f"${idx}"))
        params.append(list(user_scope_warehouses)); idx += 1
    if plan_type:
        conditions.append(f"p.plan_type = ${idx}"); params.append(plan_type); idx += 1
    if status:
        statuses = [s.strip() for s in status.split(',') if s.strip()]
        if statuses:
            placeholders = ', '.join(f'${idx + i}' for i in range(len(statuses)))
            conditions.append(f"p.status IN ({placeholders})")
            params.extend(statuses); idx += len(statuses)
    if date_from:
        conditions.append(f"p.plan_date >= ${idx}"); params.append(date_from); idx += 1
    if date_to:
        conditions.append(f"p.plan_date <= ${idx}"); params.append(date_to); idx += 1
    if search:
        # ILIKE wildcard search over plan_id, warehouse, and the
        # line-side article + customer columns. production_plan_v2
        # has no `plan_name` column (the frontend synthesises the
        # label from plan_id when displaying), so we don't reference
        # it here.  EXISTS keeps the COUNT honest — joining lines
        # directly would multiply plan rows by their line count.
        like = f"%{search.strip()}%"
        conditions.append(
            f"(p.plan_id::text ILIKE ${idx} "
            f"OR p.warehouse ILIKE ${idx} "
            f"OR p.entity ILIKE ${idx} "
            f"OR EXISTS (SELECT 1 FROM production_plan_line_v2 ll "
            f"           WHERE ll.plan_id = p.plan_id "
            f"             AND (ll.fg_sku_name ILIKE ${idx} "
            f"                  OR ll.customer_name ILIKE ${idx})))"
        )
        params.append(like); idx += 1

    where = " AND ".join(conditions) if conditions else "TRUE"
    total = await conn.fetchval(
        f"SELECT COUNT(*) FROM production_plan_v2 p WHERE {where}",
        *params,
    )
    offset = (page - 1) * page_size
    rows = await conn.fetch(
        f"""
        SELECT
            p.*,
            COALESCE(l.line_count, 0)          AS line_count,
            COALESCE(l.total_planned_kg, 0)    AS total_planned_kg,
            COALESCE(l.total_planned_units, 0) AS total_planned_units,
            COALESCE(sl.lines_summary, '[]'::jsonb) AS lines_summary
        FROM production_plan_v2 p
        LEFT JOIN (
            SELECT plan_id,
                   COUNT(*)               AS line_count,
                   SUM(planned_qty_kg)    AS total_planned_kg,
                   SUM(planned_qty_units) AS total_planned_units
            FROM production_plan_line_v2
            GROUP BY plan_id
        ) l ON l.plan_id = p.plan_id
        LEFT JOIN (
            SELECT plan_id,
                   jsonb_agg(
                       jsonb_build_object(
                           'plan_line_id',      plan_line_id,
                           'bom_id',            bom_id,
                           'fg_sku_name',       fg_sku_name,
                           'customer_name',     customer_name,
                           'planned_qty_kg',    planned_qty_kg,
                           'planned_qty_units', planned_qty_units,
                           'area',              area,
                           -- Drives the Create-vs-Edit Job Card button: >0 ⇒
                           -- this article already has (non-deleted) job cards.
                           'job_card_count',    (
                               SELECT COUNT(*) FROM job_card_v2 j
                               WHERE j.plan_line_id = production_plan_line_v2.plan_line_id
                                 AND j.deleted_at IS NULL
                           ),
                           -- Already-carded qty = Σ of each chain's HEAD card
                           -- (prev_job_card_id IS NULL → one head per partial
                           -- chain). remaining = planned_qty_kg − this; drives
                           -- the split "X kg left" / Create-another affordance.
                           'carded_qty_kg',     (
                               SELECT COALESCE(SUM(j.planned_qty_kg), 0)
                               FROM job_card_v2 j
                               WHERE j.plan_line_id = production_plan_line_v2.plan_line_id
                                 AND j.prev_job_card_id IS NULL
                                 AND j.deleted_at IS NULL
                           )
                       )
                       ORDER BY plan_line_id
                   ) AS lines_summary
            FROM production_plan_line_v2
            GROUP BY plan_id
        ) sl ON sl.plan_id = p.plan_id
        WHERE {where}
        ORDER BY p.plan_date DESC, p.plan_id DESC
        LIMIT ${idx} OFFSET ${idx + 1}
        """,
        *params, page_size, offset,
    )

    # asyncpg returns JSONB as a text string when no type codec is
    # registered.  Decode `lines_summary` once per row so the API
    # surface is a plain list instead of a stringified blob the client
    # would have to re-parse.
    serialised: list[dict] = []
    for r in rows:
        d = _serialize_row(r)
        raw = d.get("lines_summary")
        if isinstance(raw, str):
            try:
                d["lines_summary"] = json.loads(raw)
            except (TypeError, ValueError):
                d["lines_summary"] = []
        elif raw is None:
            d["lines_summary"] = []
        serialised.append(d)

    return {
        "results": serialised,
        "pagination": {
            "page": page, "page_size": page_size,
            "total": total or 0,
            "total_pages": ((total or 0) + page_size - 1) // page_size if total else 0,
        },
    }


async def update_plan_line(conn, plan_line_id: int, fields: dict) -> dict:
    """Partial update on a single plan line. Mirrors update_plan's shape.
    Allowed: planned_qty_kg, planned_qty_units, area, deadline_date.

    Zero/negative qty surfaces a ValueError so the router can map it to a
    clean 400 instead of bubbling the raw asyncpg CHECK violation.

    A qty change moves the line's SO reservation by the same amount (it used to
    change the line only, so SO Creation showed the wrong pending qty), raising
    OverAllocation when the SO hasn't the extra. Refused on a cancelled /
    executed plan, and below what the line's job cards already carry.
    """
    allowed = {'planned_qty_kg', 'planned_qty_units', 'area', 'deadline_date'}
    sets, params, idx = [], [], 1
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ('planned_qty_kg', 'planned_qty_units') and v is not None and float(v) <= 0:
            raise ValueError(f"{k} must be > 0")
        sets.append(f"{k} = ${idx}")
        params.append(v); idx += 1
    if not sets:
        return {"error": "no_change", "message": "No editable fields supplied"}

    qty_keys = [k for k in ('planned_qty_kg', 'planned_qty_units') if fields.get(k) is not None]
    before = None
    if qty_keys:
        before = await conn.fetchrow(
            """
            SELECT l.planned_qty_kg, l.planned_qty_units, l.linked_so_fulfillment_ids,
                   p.status AS plan_status,
                   (SELECT COALESCE(SUM(j.planned_qty_kg), 0) FROM job_card_v2 j
                     WHERE j.plan_line_id = l.plan_line_id
                       AND j.prev_job_card_id IS NULL AND j.deleted_at IS NULL) AS carded_kg
              FROM production_plan_line_v2 l
              JOIN production_plan_v2 p ON p.plan_id = l.plan_id
             WHERE l.plan_line_id = $1
               FOR UPDATE OF l
            """,
            plan_line_id,
        )
        if not before:
            return {"error": "not_found"}
        if before["plan_status"] in ('cancelled', 'executed'):
            return {"error": "plan_closed",
                    "message": f"This plan is {before['plan_status']}; its quantities can't change."}
        carded = float(before["carded_kg"] or 0)
        if 'planned_qty_kg' in qty_keys and float(fields['planned_qty_kg']) < carded - 0.001:
            return {"error": "below_carded",
                    "message": (f"{carded:g} kg of this article already has job cards, so its "
                                "quantity can't go below that. Change the job cards first.")}

    params.append(plan_line_id)
    result = await conn.fetchrow(
        f"UPDATE production_plan_line_v2 SET {', '.join(sets)} "
        f"WHERE plan_line_id = ${idx} RETURNING *",
        *params,
    )
    if not result:
        return {"error": "not_found"}
    if before is not None:
        await so_reservation.move(
            conn, plan_line_id, before["linked_so_fulfillment_ids"],
            delta_kg=float(result["planned_qty_kg"] or 0) - float(before["planned_qty_kg"] or 0),
            delta_units=float(result["planned_qty_units"] or 0) - float(before["planned_qty_units"] or 0),
            new_kg=float(result["planned_qty_kg"] or 0),
            new_units=float(result["planned_qty_units"] or 0),
        )
    return {"updated": True, "line": _serialize_row(result)}


async def update_plan(conn, plan_id: int, fields: dict) -> dict:
    """Update header fields. Allowed: plan_date, date_from, date_to,
    plan_type. Status changes go through approve/cancel."""
    allowed = {'plan_date', 'date_from', 'date_to', 'plan_type'}
    sets, params, idx = [], [], 1
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k} = ${idx}")
        params.append(v); idx += 1
    if not sets:
        return {"error": "no_change", "message": "No editable fields supplied"}
    params.append(plan_id)
    result = await conn.fetchrow(
        f"UPDATE production_plan_v2 SET {', '.join(sets)} "
        f"WHERE plan_id = ${idx} RETURNING *",
        *params,
    )
    if not result:
        return {"error": "not_found"}
    return {"updated": True, "plan": _serialize_row(result)}


async def approve_plan(conn, plan_id: int, approved_by: str) -> dict:
    """Mark plan as approved with audit stamps, then fan out per-floor job
    cards from the plan's step chain.

    Plan-approve is the SOLE entry point for job-card creation in v2 — the
    old `production_order → generate_job_cards` flow is bypassed entirely.
    Articles that already have job cards (e.g. from Create Job Card) are left
    as they are; the rest get theirs.

    Refused, before anything is approved, when an article still to be carded has
    no process steps or a step with no floor (plan_incomplete, listing them):
    approve used to skip the first quietly and copy the blank floor onto the
    second's cards, and still say "Plan approved" (audit 2026-10-23).
    """
    if not approved_by:
        return {"error": "missing_approver", "message": "approved_by is required"}
    plan = await conn.fetchrow(
        "SELECT status FROM production_plan_v2 WHERE plan_id = $1 FOR UPDATE", plan_id,
    )
    if not plan or plan["status"] not in ('draft', 'approved'):
        return {"error": "not_found_or_invalid_status"}
    problems = await approve_problems(conn, plan_id)
    if problems:
        return {"error": "plan_incomplete", "message": incomplete_message(problems),
                "problems": problems}

    # Approving an approved plan again (to card what's left) keeps the first
    # approver and time; it used to overwrite them with whoever pressed last.
    result = await conn.fetchrow(
        """
        UPDATE production_plan_v2
        SET status      = 'approved',
            approved_by = COALESCE(approved_by, $2),
            approved_at = COALESCE(approved_at, NOW())
        WHERE plan_id = $1 AND status IN ('draft','approved')
        RETURNING *
        """,
        plan_id, approved_by,
    )
    if not result:
        return {"error": "not_found_or_invalid_status"}

    # Generate job cards. Failure here rolls back the approval — the router
    # wraps us in a transaction.
    jc_result = await job_card_v2.create_job_cards_from_plan(conn, plan_id)

    # The outcome at the top level, so the screen says what actually happened
    # instead of a bare "Plan approved".
    job_cards_created = "error" not in jc_result
    lines = jc_result.get("lines") or []
    envelope = {
        "approved": True,
        "job_cards_created": job_cards_created,
        "job_card_count": sum(len(ln.get("job_card_ids") or []) for ln in lines),
        "articles_carded": sum(1 for ln in lines if ln.get("job_card_ids")),
        "articles_already_carded": sum(1 for ln in lines if ln.get("skipped") == "already_carded"),
        "plan": _serialize_row(result),
        "job_cards": jc_result,
    }
    if not job_cards_created:
        envelope["job_cards_error"] = jc_result["error"]
    return envelope


async def approve_problems(conn, plan_id: int) -> list[dict]:
    """The articles approve would card but can't: no process steps, a step with
    no floor, or steps left by several job-card chains (an article carded in
    parts and then cancelled keeps every chain's steps — one approve chain would
    run them all in a row). Articles that have job cards aren't checked."""
    rows = await conn.fetch(
        """
        SELECT l.plan_line_id, l.fg_sku_name,
               (SELECT COUNT(*) FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id) AS step_count,
               (SELECT COUNT(*) FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id AND s.stage = 'packaging') AS pack_steps,
               (SELECT array_agg(s.process_name ORDER BY s.step_order)
                  FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id
                   AND (s.floor IS NULL OR btrim(s.floor) = '')) AS no_floor
          FROM production_plan_line_v2 l
         WHERE l.plan_id = $1
           AND NOT EXISTS (SELECT 1 FROM job_card_v2 j
                            WHERE j.plan_line_id = l.plan_line_id AND j.deleted_at IS NULL)
         ORDER BY l.plan_line_id
        """,
        plan_id,
    )
    problems = []
    for r in rows:
        if not r["step_count"]:
            problems.append({"plan_line_id": r["plan_line_id"], "fg_sku_name": r["fg_sku_name"],
                             "problem": "no_steps"})
        elif r["no_floor"]:
            problems.append({"plan_line_id": r["plan_line_id"], "fg_sku_name": r["fg_sku_name"],
                             "problem": "no_floor", "steps": list(r["no_floor"])})
        elif (r["pack_steps"] or 0) > 1:
            problems.append({"plan_line_id": r["plan_line_id"], "fg_sku_name": r["fg_sku_name"],
                             "problem": "several_chains"})
    return problems


def incomplete_message(problems: list[dict], *, shown: int = 5) -> str:
    parts = []
    for p in problems[:shown]:
        name = p.get("fg_sku_name") or f"Line {p.get('plan_line_id')}"
        if p["problem"] == "no_steps":
            parts.append(f"{name} has no process steps")
        elif p["problem"] == "several_chains":
            parts.append(f"{name} has steps from more than one earlier job card chain")
        else:
            parts.append(f"{name}: no floor for {', '.join(s or 'a step' for s in p['steps'])}")
    more = len(problems) - shown
    tail = f"; and {more} more" if more > 0 else ""
    return ("These articles can't be carded yet: " + "; ".join(parts) + tail
            + ". Set the floors on the plan's lines, or card the article with Create Job Card.")


_SPLIT_MODES = ("per_line", "sku", "customer")


def _stored_first_floor(member: dict, fallback: str) -> str:
    """A merge member's first-step floor as stored (trimmed), for display and
    pre-fill; `fallback` (the lowercased grouping floor) if it has none."""
    steps = member.get("steps") or []
    stored = (steps[0].get("floor") or "").strip() if steps else ""
    return stored or fallback


async def validate_process_merge(conn, plan_ids: list[int], by: str = "rm") -> dict:
    """Group the selected plans' UNCARDED lines into cross-product process-merge
    clusters. Two lines can share a merged process run iff they match on
    (factory, entity, stage-1 floor, RM-article set). The RM set is the DISTINCT
    material_sku_name of the line's BOM where item_type='rm' — so two DIFFERENT
    FGs whose BOMs list the same raw materials qualify (the "same BOM RM
    articles" rule), NOT bom_id equality.

    Read-only. Returns {"groups": [...], "ineligible": [...]}: every group with
    >=2 members is mergeable; singletons, started / RM-less lines, and lines whose
    cards the merge could not delete (job_card_v2.rebuild_refusal) come back as
    ineligible with a reason so the UI can explain why nothing merged. Each group
    carries suggested_sfg, the shared SFG the wizard starts from
    (_stamp_suggested_sfg).

    by="process" clusters on (factory, entity, stage-1 floor, FIRST PROCESS NAME)
    instead of a shared RM article: products that start with the same process on
    the same floor can share one process card even when their raw materials
    differ (twelve kinds of dates all "Sorting" on one floor). The group key then
    carries "process"; rm_articles holds whatever RM the members do share, often
    nothing. create_merged_process_run accepts such a group on the same rule.
    """
    by = "process" if str(by or "").strip().lower() == "process" else "rm"
    ids = [int(p) for p in (plan_ids or []) if p is not None]
    if not ids:
        return {"groups": [], "ineligible": []}

    rows = await conn.fetch(
        f"""
        SELECT l.plan_line_id, l.plan_id, l.fg_sku_name, l.bom_id,
               l.planned_qty_kg, l.planned_qty_units,
               p.status                 AS plan_status,
               lower(trim(p.warehouse)) AS factory,
               lower(trim(p.entity))    AS entity,
               -- RM is consumed at the FIRST step, so that step's floor is the
               -- merge-relevant floor (a line's later steps sit on other floors).
               (SELECT lower(trim(s.floor))
                  FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id
                 ORDER BY s.step_order
                 LIMIT 1)                AS floor1,
               (SELECT btrim(s.process_name)
                  FROM production_plan_step_v2 s
                 WHERE s.plan_line_id = l.plan_line_id
                 ORDER BY s.step_order
                 LIMIT 1)                AS process1,
               -- Fingerprint = sorted DISTINCT RM article names for the line's
               -- BOM. Equal fingerprints => "same BOM RM articles" across
               -- different bom_ids / different FGs.
               (SELECT string_agg(DISTINCT lower(trim(bl.material_sku_name)), ' | '
                                  ORDER BY lower(trim(bl.material_sku_name)))
                  FROM bom_line bl
                 WHERE bl.bom_id = l.bom_id
                   AND lower(bl.item_type) = 'rm')  AS rm_fingerprint,
               (SELECT COUNT(*) FROM job_card_v2 j
                 WHERE j.plan_line_id = l.plan_line_id
                   AND j.deleted_at IS NULL)         AS jc_count,
               -- A line's chain is "started" (non-mergeable) once ANY card has
               -- moved past the editable locked/unlocked state. Carded-but-
               -- unstarted lines ARE mergeable — the merge rebuilds them.
               (SELECT COUNT(*) FROM job_card_v2 j
                 WHERE j.plan_line_id = l.plan_line_id
                   AND j.deleted_at IS NULL
                   AND j.status NOT IN ('locked','unlocked')) AS jc_started,
               -- Any card, cancelled ones too: the merge deletes them all.
               EXISTS (SELECT 1 FROM job_card_v2 j
                        WHERE j.plan_line_id = l.plan_line_id) AS has_cards,
               -- Made against a projection with no SO yet: a merged run refuses it.
               {projection_orders.line_wait_sql("l")}
        FROM production_plan_line_v2 l
        JOIN production_plan_v2 p ON p.plan_id = l.plan_id
        WHERE l.plan_id = ANY($1::int[])
        ORDER BY l.plan_line_id
        """,
        ids,
    )

    # Each line's planned process steps — the "processes to be merged" the modal
    # lists so the operator sees what's being folded into the shared process.
    line_ids = [r["plan_line_id"] for r in rows]
    steps_by_line: dict[int, list] = {}
    if line_ids:
        for s in await conn.fetch(
            "SELECT plan_line_id, step_order, process_name, stage, floor "
            "FROM production_plan_step_v2 WHERE plan_line_id = ANY($1::int[]) "
            "ORDER BY plan_line_id, step_order",
            line_ids,
        ):
            steps_by_line.setdefault(s["plan_line_id"], []).append({
                "step_order": s["step_order"], "process_name": s["process_name"],
                "stage": s["stage"], "floor": s["floor"],
            })

    ineligible: list[dict] = []
    eligible: list[tuple] = []   # (base, factory, entity, floor1, rm_set, process1)
    for r in rows:
        base = {
            "plan_id": r["plan_id"],
            "plan_line_id": r["plan_line_id"],
            "fg_sku_name": r["fg_sku_name"],
            "bom_id": r["bom_id"],
            "planned_qty_kg": float(r["planned_qty_kg"]) if r["planned_qty_kg"] is not None else None,
            "planned_qty_units": float(r["planned_qty_units"]) if r["planned_qty_units"] is not None else None,
            "steps": steps_by_line.get(r["plan_line_id"], []),
            # Carded-but-unstarted: mergeable, but the merge REBUILDS the existing
            # (unstarted) cards — the UI badges it so the operator knows.
            "carded": bool(r["jc_count"]),
        }
        if r["plan_status"] == 'cancelled':
            ineligible.append({**base, "reason": "Plan is cancelled"})
            continue
        if r.get("waiting_for_so"):
            # create_merged_process_run refuses it (projection_not_linked).
            ineligible.append({**base, "reason": ("Made against a projection with no SO yet. "
                                                  "Link it to an SO on SO Creation first.")})
            continue
        if r["jc_started"]:
            ineligible.append({**base, "reason": "Job cards already started"})
            continue
        if r["has_cards"]:
            # Cards the merge can't delete (the floor asked material for one, a
            # BOM amendment names one, or cancelled cards whose records are kept):
            # create_merged_process_run refuses them, so they are never offered.
            blocked = await job_card_v2.rebuild_refusal(conn, r["plan_line_id"])
            if blocked is not None:
                ineligible.append({**base, "reason": blocked["reason"]})
                continue
        if not r["rm_fingerprint"]:
            ineligible.append({**base, "reason": "BOM has no raw-material lines"})
            continue
        if not r["floor1"]:
            ineligible.append({**base, "reason": "Line has no process step / floor"})
            continue
        if by == "process" and not (r.get("process1") or "").strip():
            ineligible.append({**base, "reason": "First step has no process"})
            continue
        if by == "process" and process_rules.is_packing_process(r.get("process1")):
            # A merged run is one shared process card feeding each product's own
            # packing card; a line that STARTS with packing ("Packaging", "Sorting
            # + Packing") has nothing before it to share.
            ineligible.append({**base, "reason": "Its first process is packing, which stays per product"})
            continue
        rm_set = [a for a in r["rm_fingerprint"].split(" | ") if a]
        eligible.append((base, r["factory"], r["entity"], r["floor1"], rm_set,
                         (r.get("process1") or "").strip()))

    if by == "process":
        # Same first process + factory + entity + stage-1 floor. One bucket per
        # key, so a line is in at most one group.
        by_proc: dict[tuple, list] = {}
        for base, factory, entity, floor1, rm_set, process1 in eligible:
            by_proc.setdefault((factory, entity, floor1, process1.lower()), []).append(
                (base, rm_set, process1))
        proc_groups: list[dict] = []
        for (factory, entity, floor1, _), items in by_proc.items():
            if len(items) < 2:
                continue
            members = [b for b, _, _ in items]
            shared = set.intersection(*[set(rs) for _, rs, _ in items])
            proc_groups.append({
                "key": {"factory": factory, "entity": entity,
                        "floor": _stored_first_floor(members[0], floor1),
                        "process": items[0][2],
                        "rm_articles": sorted(shared)},
                "members": members,
                "total_qty_kg": sum(m["planned_qty_kg"] or 0.0 for m in members),
                "total_qty_units": sum(m["planned_qty_units"] or 0.0 for m in members),
                "mergeable": True,
            })
        grouped = {m["plan_line_id"] for g in proc_groups for m in g["members"]}
        for base, *_ in eligible:
            if base["plan_line_id"] not in grouped:
                ineligible.append({**base, "reason": "No other selected product has the same "
                                                     "first process on the same factory + floor"})
        await _stamp_suggested_sfg(conn, proc_groups)
        return {"groups": proc_groups, "ineligible": ineligible}

    # Cluster by (factory, entity, stage-1 floor, ONE shared RM article). A line
    # is bucketed under EVERY RM it carries, so any two lines that share >=1 RM
    # (same factory/floor/entity) land in the same bucket — the "one common RM is
    # enough" rule. Buckets with an identical member set are then folded into one
    # group, unioning their shared-RM labels (that is the old exact-set case).
    by_rm: dict[tuple, list] = {}
    for base, factory, entity, floor1, rm_set, _process1 in eligible:
        for rm in rm_set:
            by_rm.setdefault((factory, entity, floor1, rm), []).append(base)

    out_groups: list[dict] = []
    by_memberset: dict[frozenset, dict] = {}
    for (factory, entity, floor1, rm), members in by_rm.items():
        if len(members) < 2:
            continue
        mset = frozenset(m["plan_line_id"] for m in members)
        grp = by_memberset.get(mset)
        if grp is None:
            grp = {
                # Grouped on the lowercased floor, but sent back as stored: the
                # wizard pre-fills floors from it and the merge endpoint checks
                # them against allowed_floors exactly, so "roasting area" was
                # refused for a user assigned to "Roasting Area".
                "key": {"factory": factory, "entity": entity,
                        "floor": _stored_first_floor(members[0], floor1),
                        "rm_articles": [rm]},
                "members": members,
                "total_qty_kg": sum(m["planned_qty_kg"] or 0.0 for m in members),
                "total_qty_units": sum(m["planned_qty_units"] or 0.0 for m in members),
                "mergeable": True,
            }
            by_memberset[mset] = grp
            out_groups.append(grp)
        elif rm not in grp["key"]["rm_articles"]:
            grp["key"]["rm_articles"].append(rm)

    # Any eligible line that joined NO group (nothing else shares its
    # factory/floor + any RM) is surfaced with a reason.
    grouped = {m["plan_line_id"] for g in out_groups for m in g["members"]}
    for base, *_ in eligible:
        if base["plan_line_id"] not in grouped:
            ineligible.append({**base, "reason": "No other selected product shares its factory + floor + any RM article"})

    await _stamp_suggested_sfg(conn, out_groups)
    return {"groups": out_groups, "ineligible": ineligible}


async def _stamp_suggested_sfg(conn, groups: list[dict]) -> None:
    """Set each merge group's suggested_sfg: the SFG its products already make,
    so the wizard starts from it instead of a made-up name. A product's own SFG
    is what its cards feed packing (carded lines), else the SFG#### its routing
    makes; when every member has one and they are the same, that is it. Failing
    that, the articles' standard SFG (sfg_canonical_map) when they all share one;
    else None — the planner types one, or a blank lets the merge use the first
    product's routed SFG."""
    members = {m["plan_line_id"]: m for g in groups for m in g["members"]}
    if not members:
        return
    card_sfg: dict[int, str] = {}
    carded = [plid for plid, m in members.items() if m["carded"]]
    if carded:
        for r in await conn.fetch(
            """
            SELECT plan_line_id, array_agg(DISTINCT input_code) AS codes
              FROM job_card_v2
             WHERE plan_line_id = ANY($1::int[]) AND deleted_at IS NULL
               AND output_kind = 'FG' AND input_code IS NOT NULL
             GROUP BY plan_line_id
            """,
            carded,
        ):
            codes = {c.strip() for c in (r["codes"] or []) if c and c.strip()}
            if len(codes) == 1:
                card_sfg[r["plan_line_id"]] = codes.pop()
    routed: dict[int, str] = {}
    bom_ids = sorted({m["bom_id"] for m in members.values() if m["bom_id"]})
    if bom_ids:
        # _resolve_sfg_seam_code for every member BOM at once.
        for r in await conn.fetch(
            """
            SELECT DISTINCT ON (bom_id) bom_id, output_code
              FROM bom_process_route
             WHERE bom_id = ANY($1::int[]) AND output_kind = 'SFG'
               AND output_code IS NOT NULL
             ORDER BY bom_id, step_number
            """,
            bom_ids,
        ):
            if (r["output_code"] or "").strip():
                routed[r["bom_id"]] = r["output_code"].strip()

    def _agreed(values) -> str | None:
        vals = set(values)
        return vals.pop() if len(vals) == 1 and None not in vals else None

    from app.modules.production.services.sfg_canonical import resolve_canonical_sfg_db
    standard: dict[int, str | None] = {}
    for g in groups:
        sfg = _agreed(card_sfg.get(m["plan_line_id"]) or routed.get(m["bom_id"]) for m in g["members"])
        if sfg is None:
            for m in g["members"]:
                if m["plan_line_id"] not in standard:
                    name = await resolve_canonical_sfg_db(conn, m["fg_sku_name"], g["key"]["entity"])
                    standard[m["plan_line_id"]] = (name or "").strip() or None
            sfg = _agreed(standard[m["plan_line_id"]] for m in g["members"])
        g["suggested_sfg"] = sfg


async def split_plan(conn, plan_id: int, mode: str = "per_line") -> dict:
    """Split a DRAFT plan's lines into separate plans.

    A daily plan can bundle many products under one plan_id / SO (e.g. plan
    58795071 = 15 SKUs). This regroups its lines into distinct plans so each
    appears on its own. Steps reference plan_line_id (not plan_id) and a draft
    plan has no job cards yet, so the split is a pure repoint — no step copy,
    no JC rewrite, and quantities/fulfilment bookkeeping are untouched (the
    same lines, just regrouped).

    mode:
      * per_line — one new plan per plan-line (finest).
      * sku      — group lines by fg_sku_name.
      * customer — group lines by customer_name.

    The FIRST group keeps the original plan_id; groups 2..N get fresh plan_ids.

    APPROVED / executed plans are refused (status != draft): those carry job
    cards, MRP output and draft indents that would need re-derivation — out of
    scope for this v1. Returns ``{"source_plan_id", "mode", "plan_count",
    "plans": [{"plan_id", "plan_line_ids", "kept_original"}]}`` or an ``error``.
    """
    if mode not in _SPLIT_MODES:
        return {"error": "invalid_mode", "mode": mode, "allowed": list(_SPLIT_MODES)}

    plan = await conn.fetchrow(
        """
        SELECT plan_id, entity, warehouse, plan_type, plan_date,
               date_from, date_to, status
        FROM   production_plan_v2 WHERE plan_id = $1
        """,
        plan_id,
    )
    if not plan:
        return {"error": "plan_not_found"}
    if plan["status"] != "draft":
        return {
            "error": "not_draft",
            "status": plan["status"],
            "message": ("Only draft plans can be split. Approved/executed plans "
                        "carry job cards, MRP and indents that need re-derivation."),
        }
    # Defensive: a draft normally has no JCs, but never split out from under
    # already-generated cards.
    jc_n = await conn.fetchval(
        "SELECT COUNT(*) FROM job_card_v2 WHERE plan_id = $1 AND deleted_at IS NULL",
        plan_id,
    )
    if jc_n:
        return {
            "error": "has_job_cards",
            "count": jc_n,
            "message": "Plan already has job cards; split before approval.",
        }

    lines = await conn.fetch(
        """
        SELECT plan_line_id, fg_sku_name, customer_name
        FROM   production_plan_line_v2
        WHERE  plan_id = $1
        ORDER  BY plan_line_id
        """,
        plan_id,
    )
    if len(lines) <= 1:
        return {"error": "nothing_to_split", "line_count": len(lines),
                "message": "Plan has 0 or 1 line; nothing to split."}

    def _key(ln):
        if mode == "sku":
            return (ln["fg_sku_name"] or "").strip().lower()
        if mode == "customer":
            return (ln["customer_name"] or "").strip().lower()
        return ln["plan_line_id"]   # per_line

    groups: dict = {}
    order: list = []
    for ln in lines:
        k = _key(ln)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(ln["plan_line_id"])

    if len(order) <= 1:
        return {"error": "nothing_to_split", "group_count": len(order),
                "message": f"All lines fall into one group under mode='{mode}'."}

    result_plans = [{
        "plan_id": plan_id,
        "plan_line_ids": groups[order[0]],
        "kept_original": True,
    }]
    for k in order[1:]:
        async def _insert_plan_header(_p=plan):
            candidate = new_short_time_id()
            return await conn.fetchval(
                """
                INSERT INTO production_plan_v2 (
                    plan_id, entity, warehouse, plan_type, plan_date,
                    date_from, date_to, status, revision_number
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, 'draft', 0)
                RETURNING plan_id
                """,
                candidate, _p["entity"], _p["warehouse"], _p["plan_type"],
                _p["plan_date"], _p["date_from"], _p["date_to"],
            )
        new_plan_id = await insert_with_pk_retry(conn, _insert_plan_header)
        await conn.execute(
            "UPDATE production_plan_line_v2 SET plan_id = $1 WHERE plan_line_id = ANY($2)",
            new_plan_id, groups[k],
        )
        result_plans.append({
            "plan_id": new_plan_id,
            "plan_line_ids": groups[k],
            "kept_original": False,
        })

    logger.info("Split plan_id=%d into %d plans (mode=%s)",
                plan_id, len(result_plans), mode)
    return {
        "source_plan_id": plan_id,
        "mode": mode,
        "plan_count": len(result_plans),
        "plans": result_plans,
    }


# Job card states a plan cancel takes with it: nothing has been made on them yet
# (the states cancel_job_card accepts). A card further along has to be stopped or
# finished on its own first (agreed 2026-10-24).
_UNSTARTED_JC = ('locked', 'unlocked', 'assigned', 'material_received')


def _card_list(cards, *, shown: int = 5) -> str:
    named = [f"{c['job_card_number']} ({(c['status'] or '').replace('_', ' ')})"
             for c in cards[:shown]]
    more = len(cards) - shown
    return ", ".join(named) + (f" and {more} more" if more > 0 else "")


async def _cancel_plan_cards(conn, plan_id: int, *, reason: str, actor: str | None) -> dict:
    """Cancel every job card of a plan that is being cancelled, or refuse.

    Cancelling a plan used to leave its cards live, so the floors went on making
    an order whose SO qty was already back to pending (audit 2026-10-23). Refused,
    before anything is written, when a card has started (stop or finish it first)
    or is part of a merged process run shared with other products. Otherwise every
    card goes, whole chains at once (nothing to join around), keeping the same
    snapshot a single cancel keeps.
    """
    cards = await conn.fetch(
        """
        SELECT job_card_id, job_card_number, status, process_group_id
          FROM job_card_v2
         WHERE plan_id = $1 AND deleted_at IS NULL AND status <> 'cancelled'
         ORDER BY plan_line_id, step_number
           FOR UPDATE
        """,
        plan_id,
    )
    started = [c for c in cards if c["status"] not in _UNSTARTED_JC]
    if started:
        return {"error": "plan_has_started_cards",
                "message": ("Work has started on this plan, so it can't be cancelled: "
                            f"{_card_list(started)}. Stop or finish those job cards first."),
                "job_cards": [{"job_card_id": c["job_card_id"],
                               "job_card_number": c["job_card_number"],
                               "status": c["status"]} for c in started]}
    merged = [c for c in cards if c["process_group_id"] is not None]
    if merged:
        return {"error": "merged_run",
                "message": (f"{_card_list(merged)} belong to a merged process run shared with "
                            "other products, so this plan can't be cancelled on its own.")}
    for c in cards:
        snapshot = await job_card_v2.get_job_card(conn, c["job_card_id"])
        await conn.execute(
            """
            UPDATE job_card_v2
               SET status              = 'cancelled',
                   deleted_at          = NOW(),
                   deleted_by          = $2,
                   cancellation_reason = $3,
                   cancelled_snapshot  = $4::jsonb
             WHERE job_card_id = $1
            """,
            c["job_card_id"], actor, reason,
            json.dumps(snapshot, default=str, ensure_ascii=False),
        )
    return {"job_cards_cancelled": len(cards)}


async def _release_plan_reservations(conn, plan_id: int) -> dict:
    """Give back what each of the plan's lines holds on its SO rows. Lines tied
    to several rows go first: their share of a row is worked out against the
    other lines' qty while those still hold it."""
    lines = await conn.fetch(
        """
        SELECT plan_line_id, planned_qty_kg, planned_qty_units, linked_so_fulfillment_ids
          FROM production_plan_line_v2
         WHERE plan_id = $1
        """,
        plan_id,
    )
    lines = sorted(lines, key=lambda ln: len(ln["linked_so_fulfillment_ids"] or []) <= 1)
    kg = units = 0.0
    for ln in lines:
        parts = await so_reservation.release(
            conn, ln["plan_line_id"], ln["linked_so_fulfillment_ids"],
            kg=ln["planned_qty_kg"], units=ln["planned_qty_units"],
        )
        k, u = so_reservation.total(parts)
        kg, units = kg + k, units + u
    return {"kg": round(kg, 3), "units": round(units, 3)}


async def _cancel_plan_lines(conn, plan_id: int) -> None:
    """A cancelled or deleted plan's lines read 'cancelled' too (2026-12-17; they
    used to stay 'planned')."""
    await conn.execute(
        "UPDATE production_plan_line_v2 SET status = 'cancelled' WHERE plan_id = $1",
        plan_id,
    )


async def cancel_plan(conn, plan_id: int, reason: str = "", *,
                      cancelled_by: str | None = None) -> dict:
    """Cancel a plan: its job cards are cancelled with it and its lines give
    their qty back to the linked so_fulfillment_v2 rows, so the same qty can be
    re-planned. Refused when work has started on any card (_cancel_plan_cards).
    The reason is kept on the plan.
    """
    reason = (reason or "").strip()
    if not reason:
        return {"error": "missing_reason", "message": "Say why the plan is being cancelled."}
    plan = await conn.fetchrow(
        "SELECT status FROM production_plan_v2 WHERE plan_id = $1 FOR UPDATE", plan_id,
    )
    if not plan or plan["status"] == 'cancelled':
        return {"error": "not_found_or_already_cancelled"}
    cards = await _cancel_plan_cards(conn, plan_id, reason=f"[PLAN_CANCEL] {reason}",
                                     actor=cancelled_by)
    if cards.get("error"):
        return cards
    released = await _release_plan_reservations(conn, plan_id)
    result = await conn.fetchrow(
        """
        UPDATE production_plan_v2
        SET status              = 'cancelled',
            cancellation_reason = $2
        WHERE plan_id = $1
        RETURNING *
        """,
        plan_id, f"[cancelled by {cancelled_by}] {reason}" if cancelled_by else reason,
    )
    await _cancel_plan_lines(conn, plan_id)
    return {"cancelled": True, "plan": _serialize_row(result),
            "job_cards_cancelled": cards["job_cards_cancelled"], "released": released}


async def delete_plan(conn, plan_id: int, *, reason: str, deleted_by: str) -> dict:
    """Hard-deactivate an APPROVED plan.

    Differs from cancel_plan in two ways:
      1. Only valid when the plan is currently `approved` (the operator-facing
         UX maps draft→Cancel and approved→Delete so the intent is clearer).
      2. Tags the audit row with the `deleted_by` operator + reason. We
         reuse the existing status='cancelled' enum value (no schema
         change) but record the action in cancellation_reason so the
         distinction stays in the row's history.
    The caller fans out a notification email to all admin users — that's the
    router's job since this service stays pure and the mail helper lives in
    services/mail_service.

    Like cancel_plan, the job cards go with the plan (they used to be left live
    for someone to cancel one by one), refused when work has started on any;
    the lines give their qty back to the linked so_fulfillment_v2 rows.

    Returns {"deleted": True, "plan": {...}, "job_cards_cancelled", "released"}
    on success; otherwise {"error": ...}.
    """
    plan = await conn.fetchrow(
        "SELECT status FROM production_plan_v2 WHERE plan_id = $1 FOR UPDATE", plan_id,
    )
    if not plan or plan["status"] != 'approved':
        return {"error": "not_found_or_invalid_status"}
    cards = await _cancel_plan_cards(conn, plan_id, reason=f"[PLAN_DELETE] {reason}",
                                     actor=deleted_by or None)
    if cards.get("error"):
        return cards
    released = await _release_plan_reservations(conn, plan_id)
    result = await conn.fetchrow(
        """
        UPDATE production_plan_v2
        SET status              = 'cancelled',
            cancellation_reason = $2
        WHERE plan_id = $1
        RETURNING *
        """,
        plan_id, f"[deleted by {deleted_by or 'unknown'}] {reason}".strip(),
    )
    await _cancel_plan_lines(conn, plan_id)
    return {"deleted": True, "plan": _serialize_row(result),
            "job_cards_cancelled": cards["job_cards_cancelled"], "released": released}


# ---------------------------------------------------------------------------
# Step-level CRUD
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Admin step-edit → JC sync helpers
#
# When an admin edits a plan's step structure post-approval, the spawned
# job cards (snapshot at create_job_cards_from_plan time) drift out of
# sync with the plan record.  The helpers below propagate those edits
# back onto the JC chain when it's safe to do so.
#
# Safe = every JC on the line is in 'locked' or 'unlocked' state.  Once
# any JC has been assigned / received material / been worked on, we
# refuse to restructure — the admin needs to cancel + re-approve the
# plan to regenerate the JC chain.
# ---------------------------------------------------------------------------

# JC states that may be safely mutated by an admin plan-side edit. Past
# this point the floor has started interacting with the JC and silent
# server-side mutations would surprise the operator.
_JC_SAFE_TO_MUTATE = ("locked", "unlocked")


async def _line_jcs_safety(conn, plan_line_id: int) -> dict:
    """Snapshot every JC on this plan line and report whether they're
    safe to mutate together.

    Returns: {"safe": bool, "jcs": [...], "blocking": [(jc_id, status), ...]}
    """
    rows = await conn.fetch(
        """
        SELECT job_card_id, plan_step_id, step_number, status,
               prev_job_card_id, next_job_card_id, output_code, process_group_id
        FROM job_card_v2
        WHERE plan_line_id = $1 AND deleted_at IS NULL
        ORDER BY step_number
        """,
        plan_line_id,
    )
    jcs = [dict(r) for r in rows]
    blocking = [
        (j["job_card_id"], j["status"]) for j in jcs
        if j["status"] not in _JC_SAFE_TO_MUTATE
    ]
    return {"safe": not blocking, "jcs": jcs, "blocking": blocking}


def _steps_locked_refusal(jcs: list[dict]) -> dict | None:
    """Why a line's plan steps can't be added, reordered or deleted while it has
    these live cards (_line_jcs_safety's), or None.

    The job-card resync after a step change (_resync_jcs_after_step_change)
    rewires the line's cards as ONE chain of their own. On a line in a merged
    process run that cut its packaging off the shared process card (or fed the
    whole run to one product); on a line carded as several chains it joined them
    into one. Both are refused before anything is written, as Edit refuses them
    (job_card_v2.line_edit_refusal).
    """
    return _steps_locked_by(
        merged_run=any(j.get("process_group_id") is not None for j in jcs),
        heads=sum(1 for j in jcs if j.get("prev_job_card_id") is None),
    )


def _steps_locked_by(*, merged_run: bool, heads: int) -> dict | None:
    """_steps_locked_refusal from what it counts on the line's live cards: whether
    any is in a merged process run, and how many chain heads there are. get_plan
    sends the same (steps_locked) so Plan Detail refuses before its first request."""
    if merged_run:
        return {
            "error": "steps_locked_by_cards", "reason": "merged_run",
            "message": ("This article's job cards are part of a merged process run shared "
                        "with other products, so its steps can't be added, moved or removed "
                        "here: the job cards would be cut off from the run. Leave the steps "
                        "as they are."),
        }
    if heads > 1:
        return {
            "error": "steps_locked_by_cards", "reason": "multiple_chains", "chains": heads,
            "message": (f"This article was carded in {heads} separate chains, so its steps "
                        "can't be added, moved or removed here: the job cards would be joined "
                        "into one chain. Leave the steps as they are, or ask an admin to "
                        "cancel the chains that are no longer needed."),
        }
    return None


async def _sync_jc_attrs_from_step(
    conn,
    *,
    step_id: int,
    process_name: str | None = None,
    stage: str | None = None,
    floor: str | None = None,
) -> dict:
    """Propagate label-only step edits (process_name / stage / floor) to
    the matching job_card_v2 row.  Restricted to safe-state JCs so an
    in-flight operator doesn't see their stage flip mid-shift.
    """
    sets, params = [], []
    if process_name is not None:
        sets.append(f"process_name = ${len(params) + 1}")
        params.append(process_name)
    if stage is not None:
        sets.append(f"stage = ${len(params) + 1}")
        params.append(stage)
    if floor is not None:
        sets.append(f"floor = ${len(params) + 1}")
        params.append(floor)
    if not sets:
        return {"applied": False, "updated": 0, "reason": "no_label_fields"}
    params.append(step_id)
    safe_states_clause = (
        "status IN ("
        + ", ".join(f"'{s}'" for s in _JC_SAFE_TO_MUTATE)
        + ")"
    )
    result = await conn.execute(
        f"""
        UPDATE job_card_v2
        SET {", ".join(sets)}
        WHERE plan_step_id = ${len(params)}
              AND deleted_at IS NULL
              AND {safe_states_clause}
        """,
        *params,
    )
    # asyncpg returns "UPDATE <n>"
    try:
        n = int(result.split()[-1])
    except (ValueError, IndexError):
        n = 0
    # Did we leave any blocked JCs?  Surface them so the admin sees.
    blocked_rows = await conn.fetch(
        f"""
        SELECT job_card_id, status FROM job_card_v2
        WHERE plan_step_id = $1 AND deleted_at IS NULL
              AND NOT ({safe_states_clause})
        """,
        step_id,
    )
    return {
        "applied": True,
        "updated": n,
        "blocked": [
            {"job_card_id": r["job_card_id"], "status": r["status"]}
            for r in blocked_rows
        ],
    }


async def _resync_jcs_after_step_change(
    conn, plan_line_id: int, reason: str,
) -> dict:
    """Rewalk the line's plan_step chain and align every JC's
    step_number + prev/next pointers + input/output kind + status with
    the new ordering.  Used after reorder / add / delete to keep the
    spawned JC chain consistent with the plan record.

    Refuses to mutate when any JC on the line has progressed past
    'unlocked' (i.e. material received, work in progress, etc.) — the
    admin sees the warning and can cancel + re-approve if a full
    regeneration is needed.

    Skips the resync entirely when the line has no JCs at all (the
    plan is approved but the JC fan-out hasn't run, or every JC has
    been soft-deleted).
    """
    safety = await _line_jcs_safety(conn, plan_line_id)
    if not safety["jcs"]:
        return {"applied": False, "skipped_reason": "no_jcs"}
    # A merged run's line: never rewired as one chain of its own (the step routes
    # refuse it first, _steps_locked_refusal). Heads are not counted here: the
    # card add_step just spawned is a head until this resync links it after the
    # tail, and the routes refuse a several-chain line on its cards as they were
    # before any write.
    if any(j.get("process_group_id") is not None for j in safety["jcs"]):
        locked = _steps_locked_by(merged_run=True, heads=0)
        return {"applied": False, "skipped_reason": locked["reason"], "message": locked["message"]}
    if not safety["safe"]:
        return {
            "applied": False,
            "skipped_reason": "jc_in_flight",
            "blocking_jcs": [
                {"job_card_id": jid, "status": st}
                for jid, st in safety["blocking"]
            ],
            "message": (
                "Some job cards have already started — plan record updated "
                "but JC chain left as-is. Cancel + re-approve to regenerate."
            ),
        }

    plan_steps = await conn.fetch(
        """
        SELECT step_id, step_order, process_name, stage, floor
        FROM production_plan_step_v2
        WHERE plan_line_id = $1
        ORDER BY step_order
        """,
        plan_line_id,
    )
    # Map plan_step_id → JC row.  After add_step + JC spawn, the new JC
    # exists; after delete_step, we expect zero matching JC entries for
    # the removed plan_step (we hard-delete via cancel_job_card_v2 path).
    by_step = {j["plan_step_id"]: j for j in safety["jcs"]}

    ordered_jcs: list[dict] = []
    for ps in plan_steps:
        jc = by_step.get(ps["step_id"])
        if jc is None:
            continue
        ordered_jcs.append({**jc, "plan_step": dict(ps)})

    if not ordered_jcs:
        return {"applied": False, "skipped_reason": "no_matching_jcs"}

    # Two-pass step_number rewrite — UNIQUE(plan_id, plan_line_id,
    # step_number) does not exist on job_card_v2 (so we don't strictly
    # need two passes), but job_card_number is UNIQUE and we want to
    # avoid a transient collision if we ever rebuild it.  We don't
    # rebuild job_card_number — historical identifier — so a single
    # pass is enough.
    # SFG codes: each card keeps the SFG it makes (output_code) — a reorder or
    # an added step moves cards, it doesn't change what they make, and these
    # codes are the planner's (Create / Edit Job Card) or Approve's. The next card
    # opens with its predecessor's code; the last makes the finished goods. This
    # used to clear every code on chains of 3+ cards and swap a 2-card chain's
    # code for the routed SFG####.
    n = len(ordered_jcs)
    kept = [(item.get("output_code") or "").strip() or None for item in ordered_jcs]
    if not any(kept):
        # A chain with no code at all (e.g. approved before Slice 3) still gets
        # the routed seam, as create_job_cards_from_plan stamps it. A routed SFG
        # article's route is exactly 2 steps, so the position-based seam is only
        # trustworthy at n==2.
        bom_id = await conn.fetchval(
            "SELECT bom_id FROM production_plan_line_v2 WHERE plan_line_id = $1",
            plan_line_id,
        )
        sfg_code = await _resolve_sfg_seam_code(conn, bom_id)
        if sfg_code and n != 2:
            logger.warning(
                "plan_line %s: routed 2-stage article (SFG %s) but chain has %d JC(s) "
                "after %s — SFG seam not materialised (expected 2)",
                plan_line_id, sfg_code, n, reason,
            )
        kept = [sfg_code if (sfg_code and n == 2 and idx == 0) else None for idx in range(n)]
    prev_jc_id: int | None = None
    prev_code: str | None = None
    for idx, item in enumerate(ordered_jcs):
        is_first = idx == 0
        is_last  = idx == n - 1
        input_kind  = "RM" if is_first else "SFG"
        input_code: str | None = None if is_first else prev_code
        output_code: str | None = None if is_last else kept[idx]
        output_kind = "FG" if is_last else ("SFG" if output_code else "WIP")
        prev_code = output_code
        new_step_number = idx + 1
        await conn.execute(
            """
            UPDATE job_card_v2
            SET step_number      = $2,
                prev_job_card_id = $3,
                input_kind       = $4,
                output_kind      = $5,
                process_name     = $6,
                stage            = $7,
                floor            = $8,
                input_code       = $9,
                output_code      = $10
            WHERE job_card_id = $1
            """,
            item["job_card_id"],
            new_step_number,
            prev_jc_id,
            input_kind, output_kind,
            item["plan_step"]["process_name"],
            (item["plan_step"]["stage"]
             or (item["plan_step"]["process_name"] or "").strip().lower().replace(" ", "_")
             or "unknown"),
            item["plan_step"]["floor"],
            input_code, output_code,
        )
        prev_jc_id = item["job_card_id"]

    # Now wire next pointers (walk again — every prev has been set, so
    # we just step forward and set each row's next to the row after it).
    for idx in range(n):
        nxt = ordered_jcs[idx + 1]["job_card_id"] if idx + 1 < n else None
        await conn.execute(
            "UPDATE job_card_v2 SET next_job_card_id = $2 WHERE job_card_id = $1",
            ordered_jcs[idx]["job_card_id"], nxt,
        )

    return {
        "applied": True,
        "reason": reason,
        "updated": n,
        "line_jc_count": len(safety["jcs"]),
    }


async def _spawn_jc_for_new_step(
    conn,
    *,
    plan_line_id: int,
    step_id: int,
) -> int | None:
    """Append a JC for a newly-added plan step, hooked to the end of the
    line's existing chain.  Returns the new job_card_id or None when
    the line has no JCs yet (the plan hasn't been approved / fanned out).
    """
    # Need the plan_id / entity / warehouse / line-level details for the
    # INSERT. Pull them off the line + plan rows.
    line = await conn.fetchrow(
        """
        SELECT l.plan_line_id, l.plan_id, l.fg_sku_name, l.customer_name,
               l.bom_id, l.planned_qty_kg, l.planned_qty_units,
               p.entity, p.warehouse
        FROM production_plan_line_v2 l
        JOIN production_plan_v2 p ON p.plan_id = l.plan_id
        WHERE l.plan_line_id = $1
        """,
        plan_line_id,
    )
    if not line:
        return None
    # If the line has no JCs (plan still in draft, never approved), do
    # not spawn anything — the regular create_job_cards_from_plan path
    # at approval time picks the new step up.
    existing = await conn.fetchval(
        "SELECT COUNT(*) FROM job_card_v2 "
        "WHERE plan_line_id = $1 AND deleted_at IS NULL",
        plan_line_id,
    )
    if not existing:
        return None
    step = await conn.fetchrow(
        """
        SELECT step_id, step_order, process_name, stage, floor
        FROM production_plan_step_v2
        WHERE step_id = $1
        """,
        step_id,
    )
    if not step:
        return None

    # The new step has the largest step_order on the line, so it's the
    # new tail.  Mark output_kind = 'FG'; the resync pass that ALWAYS runs
    # immediately after this spawn (add_step) flips the old tail from FG → WIP
    # AND (Slice 3) rewrites the whole line's SFG seam codes — so we
    # deliberately insert no input_code/output_code here rather than duplicate
    # the seam resolution and risk it diverging from _resync_jcs_after_step_change.
    candidate_jc_number = (
        f"PLAN-{line['plan_id']}-L{line['plan_line_id']}-S{step['step_order']}"
    )

    async def _insert():
        return await conn.fetchval(
            """
            INSERT INTO job_card_v2 (
                job_card_id, job_card_number,
                plan_id, plan_line_id, plan_step_id, bom_id,
                step_number, process_name, stage,
                fg_sku_name, customer_name, batch_number,
                planned_qty_kg, planned_qty_units, uom,
                input_kind, output_kind,
                factory, floor, entity,
                is_locked, locked_reason, status
            ) VALUES (
                $1, $2,
                $3, $4, $5, $6,
                $7, $8, $9,
                $10, $11, $12,
                $13, $14, $15,
                $16, $17,
                $18, $19, $20,
                TRUE, 'awaiting_previous_stage', 'locked'
            )
            RETURNING job_card_id
            """,
            new_short_time_id(),
            candidate_jc_number,
            line["plan_id"], line["plan_line_id"], step["step_id"], line["bom_id"],
            step["step_order"], step["process_name"],
            (step["stage"]
             or (step["process_name"] or "").strip().lower().replace(" ", "_")
             or "unknown"),
            line["fg_sku_name"], line["customer_name"],
            _batch_number_for_resync(line["plan_id"], line["plan_line_id"], step["step_order"]),
            line["planned_qty_kg"], line["planned_qty_units"], "KGS",
            "SFG", "FG",
            line["warehouse"], step["floor"], line["entity"],
        )

    return await insert_with_pk_retry(conn, _insert)


def _batch_number_for_resync(plan_id: int, plan_line_id: int, step_order: int) -> str:
    """Mirror job_card_v2._batch_number exactly so an add_step-spawned
    JC carries the same batch label shape as one spawned at approve time.
    """
    return f"P{plan_id}-L{plan_line_id}-S{step_order}"


async def reorder_steps(conn, plan_line_id: int, step_ids: list[int]) -> dict:
    """Reassign step_order to match the given step_ids sequence (1..N).
    Two-pass swap so the UNIQUE(plan_line_id, step_order) constraint isn't
    violated by intermediate states.

    Refused (steps_locked_by_cards) before any write on a line in a merged
    process run or carded as several chains (_steps_locked_refusal).
    """
    # Validate: all step_ids belong to plan_line_id
    rows = await conn.fetch(
        "SELECT step_id FROM production_plan_step_v2 WHERE plan_line_id = $1",
        plan_line_id,
    )
    valid_ids = {r['step_id'] for r in rows}
    if set(step_ids) != valid_ids:
        return {
            "error": "step_set_mismatch",
            "message": f"Provided step_ids must exactly match the {len(valid_ids)} "
                       f"steps belonging to plan_line_id={plan_line_id}",
        }
    # Before any write: the resync below would rewire a merged run's or a
    # several-chain line's cards as one chain.
    locked = _steps_locked_refusal((await _line_jcs_safety(conn, plan_line_id))["jcs"])
    if locked is not None:
        return locked

    # Pass 1: park each row in a positive offset above any current
    # step_order so neither the UNIQUE(plan_line_id, step_order) nor the
    # CHECK (step_order > 0) constraint is violated by intermediate
    # state.  The old implementation parked at -i which tripped the
    # CHECK constraint (existing bug; previously masked when there were
    # never any reorders against an approved plan).  step_order is
    # SMALLINT, max 32767 — N steps + offset stays well under that for
    # any realistic plan line.
    current_max = await conn.fetchval(
        "SELECT COALESCE(MAX(step_order), 0) FROM production_plan_step_v2 "
        "WHERE plan_line_id = $1",
        plan_line_id,
    ) or 0
    park_offset = int(current_max) + 1
    for i, sid in enumerate(step_ids, start=1):
        await conn.execute(
            "UPDATE production_plan_step_v2 SET step_order = $2 WHERE step_id = $1",
            sid, park_offset + i,
        )
    # Pass 2: set to final 1..N
    for i, sid in enumerate(step_ids, start=1):
        await conn.execute(
            "UPDATE production_plan_step_v2 SET step_order = $2 WHERE step_id = $1",
            sid, i,
        )

    # Propagate the new ordering to any spawned job cards (admin step
    # edits on an approved plan need to show up on the JC list too).
    jc_sync = await _resync_jcs_after_step_change(conn, plan_line_id, reason="reorder")

    return {
        "reordered": True,
        "plan_line_id": plan_line_id,
        "count": len(step_ids),
        "jc_sync": jc_sync,
    }


async def update_step(conn, step_id: int, fields: dict) -> dict:
    """Patch a step. Editable: floor, notes, std_time_min, loss_pct,
    process_name, stage. step_order goes through reorder_steps().

    Edge case: if the caller changes process_name but doesn't supply a
    new stage, derive stage from the new process_name so the row stays
    self-consistent and the downstream NOT-NULL job_card_v2.stage
    constraint isn't violated when the plan is approved. The caller
    can still override by sending stage explicitly.
    """
    allowed = {'floor', 'notes', 'std_time_min', 'loss_pct',
               'process_name', 'stage'}
    fields = dict(fields)  # local copy — avoid mutating caller dict
    if 'process_name' in fields and 'stage' not in fields:
        derived = derive_stage_from_process(fields['process_name'])
        if derived is not None:
            fields['stage'] = derived
    sets, params, idx = [], [], 1
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k} = ${idx}")
        params.append(v); idx += 1
    if not sets:
        return {"error": "no_change", "message": "No editable fields supplied"}
    params.append(step_id)
    result = await conn.fetchrow(
        f"UPDATE production_plan_step_v2 SET {', '.join(sets)} "
        f"WHERE step_id = ${idx} RETURNING *",
        *params,
    )
    if not result:
        return {"error": "not_found"}

    # Propagate label-only edits to spawned JCs.  process_name / stage /
    # floor are the only fields the JC snapshot carries from the plan
    # step at create time — the other editable fields (notes, std_time,
    # loss_pct) are plan-only.
    label_fields = {
        k: fields[k] for k in ("process_name", "stage", "floor")
        if k in fields
    }
    jc_sync: dict | None = None
    if label_fields:
        jc_sync = await _sync_jc_attrs_from_step(
            conn, step_id=step_id, **label_fields,
        )

    out = {"updated": True, "step": _serialize_row(result)}
    if jc_sync is not None:
        out["jc_sync"] = jc_sync
    return out


def derive_stage_from_process(process_name: str | None) -> str | None:
    """Derive a stage token from a process_name when the caller hasn't
    supplied one. Mirrors the legacy convention seen in the seed BOMs:

        "Sorting"     → "sorting"
        "Bar Forming" → "bar_forming"
        "De-seeding"  → "de-seeding"

    Lowercase + space → underscore. Other punctuation preserved (so
    "Slicing/Dicing/Slivering" stays as one token rather than fragmenting).
    Returns None when the input is empty/None — caller may want to bail
    on missing process_name separately rather than write an empty stage.

    Caveat (audit DERIVE-STAGE-STRING): this is pure string-munging with NO
    catalogue validation. The derived token later feeds job_card_v2.is_packing_stage,
    which gates the EGA (extra-give-away) form — so a packing operation whose
    name doesn't contain "packing"/"packaging" derives a stage that the gate
    won't recognise. Don't treat the output as a validated stage; the canonical
    classifier is processCatalog.classifySteps / master_ingest.classify_route_steps.
    A future hardening (tracked with the Create-Job-Card backend) should validate
    against the stage catalogue instead of trusting this derivation for the gate.
    """
    if not process_name:
        return None
    cleaned = process_name.strip()
    if not cleaned:
        return None
    return cleaned.lower().replace(' ', '_')


async def add_step(conn, plan_line_id: int, step_data: dict) -> dict:
    """Append a new step at end (step_order = MAX+1).

    R8/B11 Add Step path: clients send a process_name but may leave
    stage NULL (the dropdown only edits process). We derive a sensible
    stage token here so the downstream job_card_v2 INSERT (which has
    stage NOT NULL) doesn't 500 when the plan is approved.

    Refused (steps_locked_by_cards) before the step is written on a line in a
    merged process run or carded as several chains (_steps_locked_refusal).
    """
    next_order = await conn.fetchval(
        "SELECT COALESCE(MAX(step_order), 0) + 1 FROM production_plan_step_v2 "
        "WHERE plan_line_id = $1",
        plan_line_id,
    )
    process_name = (step_data.get('process_name') or '').strip()
    if not process_name:
        return {"error": "missing_process_name",
                "message": "process_name is required"}
    # The line's cards as they are before the new step (its INSERT touches
    # none): a merged run's or a several-chain line is refused before it.
    safety = await _line_jcs_safety(conn, plan_line_id)
    locked = _steps_locked_refusal(safety["jcs"])
    if locked is not None:
        return locked
    stage = step_data.get('stage') or derive_stage_from_process(process_name)
    async def _insert_step():
        return await conn.fetchrow(
            """
            INSERT INTO production_plan_step_v2 (
                step_id,
                plan_line_id, step_order, process_name, stage,
                floor, std_time_min, loss_pct, notes
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING *
            """,
            new_short_time_id(),
            plan_line_id, next_order,
            process_name,
            stage,
            step_data.get('floor'),
            step_data.get('std_time_min'),
            step_data.get('loss_pct'),
            step_data.get('notes'),
        )
    result = await insert_with_pk_retry(conn, _insert_step)

    # If the plan has already been approved + fanned out into JCs,
    # spawn a JC for the new step and rewire the chain so the floor
    # surface mirrors the new plan structure. The spawn is gated by
    # _line_jcs_safety inside the resync helper — when any existing JC
    # has progressed past 'unlocked' we leave the chain untouched and
    # report the skip so the admin sees the gap.
    jc_sync: dict | None = None
    new_jc_id: int | None = None
    if safety["jcs"] and safety["safe"]:
        new_jc_id = await _spawn_jc_for_new_step(
            conn,
            plan_line_id=plan_line_id,
            step_id=result["step_id"],
        )
        if new_jc_id is not None:
            jc_sync = await _resync_jcs_after_step_change(
                conn, plan_line_id, reason="add_step",
            )
        else:
            jc_sync = {"applied": False, "skipped_reason": "spawn_returned_none"}
    elif safety["jcs"] and not safety["safe"]:
        jc_sync = {
            "applied": False,
            "skipped_reason": "jc_in_flight",
            "blocking_jcs": [
                {"job_card_id": jid, "status": st}
                for jid, st in safety["blocking"]
            ],
            "message": (
                "Plan step added but no JC was spawned — some job cards on "
                "this line have already started. Cancel + re-approve to "
                "regenerate the chain."
            ),
        }

    out = {"added": True, "step": _serialize_row(result)}
    if new_jc_id is not None:
        # Named so the route can tell this card's floor about it once we commit.
        out["spawned_job_card_id"] = new_jc_id
    if jc_sync is not None:
        out["jc_sync"] = jc_sync
    return out


async def delete_step(conn, step_id: int) -> dict:
    """Delete a step and compact the remaining steps' ordering.

    On approved plans the matching job_card_v2 row holds a NOT NULL
    plan_step_id with ON DELETE RESTRICT (017_job_card_v2.sql:51).
    Hard-deleting the plan_step would FK-violate; the JC's downstream
    indent / consumption / output rows can't be dropped cleanly either.
    So when a matching JC exists we refuse the plan-side delete with a
    clear message — the admin's path forward is to cancel the offending
    JC (existing endpoint) or revoke the plan approval and re-plan.

    Refused (steps_locked_by_cards) first on a line in a merged process run or
    carded as several chains (_steps_locked_refusal).
    """
    old = await conn.fetchrow(
        "SELECT plan_line_id, step_order FROM production_plan_step_v2 WHERE step_id = $1",
        step_id,
    )
    if not old:
        return {"error": "not_found"}

    plan_line_id = old['plan_line_id']
    removed_order = old['step_order']
    # Renumbering the steps under a merged run's or a several-chain line's cards
    # is refused like add / reorder, before any write.
    locked = _steps_locked_refusal((await _line_jcs_safety(conn, plan_line_id))["jcs"])
    if locked is not None:
        return locked

    matching_jc = await conn.fetchrow(
        "SELECT job_card_id, status FROM job_card_v2 "
        "WHERE plan_step_id = $1 AND deleted_at IS NULL",
        step_id,
    )
    if matching_jc is not None:
        return {
            "error": "jc_exists",
            "message": (
                f"Cannot delete this step — job card {matching_jc['job_card_id']} "
                f"(status={matching_jc['status']}) still references it. "
                "Cancel that job card first, or revoke plan approval to "
                "regenerate the whole chain."
            ),
            "job_card_id": matching_jc["job_card_id"],
            "job_card_status": matching_jc["status"],
        }

    await conn.execute(
        "DELETE FROM production_plan_step_v2 WHERE step_id = $1",
        step_id,
    )
    # Compact subsequent steps' order so we don't leave gaps.
    await conn.execute(
        """
        UPDATE production_plan_step_v2
        SET step_order = step_order - 1
        WHERE plan_line_id = $1 AND step_order > $2
        """,
        plan_line_id, removed_order,
    )
    return {"deleted": True, "step_id": step_id, "plan_line_id": plan_line_id}
