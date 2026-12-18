"""R13 phased closure - per-day batches inside a v2 JC.

Each JC can host multiple batches (one per calendar day by convention
in Stage 1; Stage 2 will relax the per-day cap and the "single open"
rule). A batch opens, accumulates work (shift logs, outputs), and
closes with that day's produced qty. The close transaction also auto-
dispatches the produced qty to the next stage's JC so downstream can
start their batch.

Stage 1 compat layer (migration 036):
  This module writes through `job_card_batch_v2`, which during the
  Stage 1 window is an updatable VIEW over the original
  `job_card_phase_v2` table.  All INSERT / UPDATE / DELETE / SELECT
  pass straight to the underlying table — including FOR UPDATE row
  locks — because the view is a simple column-rename (PG auto-detects
  it as updatable, no INSTEAD OF triggers needed).

  Child tables (output / partial_dispatch / shift_log) get a sibling
  `batch_id` column kept in lockstep with the legacy `phase_id` column
  by a BEFORE INSERT/UPDATE trigger.  Old code reading `phase_id`
  still sees the same value the new code wrote to `batch_id`, and
  vice-versa.  The compat layer is dropped in migration 037 once the
  new code has been live cleanly; the view becomes the real table at
  that point.  This module needs no changes at the cutover — it
  already speaks batch_*.

DB invariants relied on (migration 029, surfaced through the view):
  * UNIQUE (job_card_id, phase_number)  -> view exposes as batch_number
  * UNIQUE (job_card_id, phase_date)    -> view exposes as batch_date
  * Partial UNIQUE uq_jcphase_one_open  -> "at most one open batch per JC"

(All three constraints stay in place for Stage 1 — Stage 2 drops the
"one open" and "one per day" rules per the operator-approved design.)

CHECK constraints from migration 030:
  * chk_jcphase_closed_at_when_closed  - status='closed' must have closed_at
  * chk_jcphase_ended_at_when_terminal - status in ('closed','cancelled')
                                          must have ended_at

R6 lock guard: open / close / cancel operations are 'operational' from
R6's point of view and route through assert_not_locked. The list endpoint
is read-only and exempt.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal

from asyncpg.exceptions import UniqueViolationError

from app.core.helpers import insert_with_pk_retry, ist_now_text, new_short_time_id
from app.modules.production.services.job_card_v2 import (
    SEND_ON_EPS_KG, assert_not_locked, kg_left_to_send, output_below_dispatched_refusal,
    output_of_other_batches_kg,
)

logger = logging.getLogger(__name__)

# B9 H2 fix: clamp yield_pct so an operator-typo (rm_consumed_kg≈0,
# produced_qty_kg=1) cannot overflow the NUMERIC(6,3) column on
# job_card_output_v2.yield_pct (max storable value 999.999).
_YIELD_PCT_MAX = 999.999

# Card statuses a batch can no longer be opened / completed on. A completed
# card has sent its output on; a closed one can't send any more, so a batch
# completed on it would dispatch past its close. An admin may still open one on
# a completed card, to add a batch that was forgotten: completing it sends on
# only what is left to send (close_batch, kg_left_to_send), and Close JC waits
# for it (close_job_card refuses an open batch).
NO_NEW_BATCH = ('completed', 'closed', 'cancelled')
NO_NEW_BATCH_FOR_ADMIN = ('closed', 'cancelled')
NO_BATCH_CLOSE = ('closed', 'cancelled')


def finished_card_refusal(job_card_id: int, status: str | None, *, closing: bool,
                          is_admin: bool = False) -> dict | None:
    """Refusal for opening (closing=False) or completing (closing=True) a batch
    on a card that is already past it; None when the card's status allows it.
    `is_admin` lets an admin open a batch on a completed card."""
    if closing:
        refused = NO_BATCH_CLOSE
    else:
        refused = NO_NEW_BATCH_FOR_ADMIN if is_admin else NO_NEW_BATCH
    if status not in refused:
        return None
    if closing:
        message = (f"Job card {job_card_id} is {status}, so its batches can't be completed "
                   "any more and nothing more can be sent on from it. Cancel the open "
                   "batch if it isn't needed.")
    elif status == 'completed':
        message = (f"Job card {job_card_id} is completed, so a new batch can't be opened on "
                   "it. Plan any further production on a new job card, or ask an admin to "
                   "add a batch that was missed.")
    else:
        message = (f"Job card {job_card_id} is {status}, so a new batch can't be opened on "
                   "it. Plan any further production on a new job card.")
    return {"error": "job_card_finished", "status": status, "message": message}


def _serialize(row) -> dict:
    out = {}
    for k, v in dict(row).items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, (datetime, date)):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# Open batch
# ---------------------------------------------------------------------------

async def open_batch(conn, *, job_card_id: int,
                     planned_qty_kg: float | None = None,
                     batch_date: date | None = None,
                     input_qty_kg: float | None = None,
                     batch_label: str | None = None,
                     notes: str | None = None,
                     reuse_if_open: bool = False,
                     is_admin: bool = False) -> dict:
    """Allocate a new batch row. batch_number = max + 1; batch_date defaults
    to today. Returns {"opened": True, "batch": <row>} or an error dict.

    Refused (job_card_finished) on a completed, closed or cancelled card; an
    admin (`is_admin`) may still open one on a completed card, to add a batch
    that was forgotten (finished_card_refusal).

    `reuse_if_open` (opt-in): when the JC already has an open batch, return
    it instead of stacking another (returns {"opened": False, "reused": True,
    "batch": <row>}). Used by the START auto-open so a re-entry / refetch can't
    pile up phantom open batches. The manual /batches/open path leaves this
    False, preserving the Stage-2 intentional multi-open behaviour below.

    Stage 2: multi-open allowed (migration 038 dropped the partial
    UNIQUE).  Concurrent /batches/open calls on the same JC now race
    cleanly against batch_number monotonicity via the FOR UPDATE on
    the parent JC row.

    `input_qty_kg` is recorded for the operator's reference (how much
    of the JC pool this batch claims to consume).  Not gated server-
    side — typo / over-claim is detected at close time by the loss-
    percent strip in the UI rollup.

    Stamps `opened_at_ist` with the IST clock face at the moment of
    open so reports can show the floor's local time without timezone
    setup.
    """
    lock_err = await assert_not_locked(conn, job_card_id)
    if lock_err:
        return lock_err

    jc = await conn.fetchrow(
        "SELECT job_card_id, status FROM job_card_v2 "
        "WHERE  job_card_id=$1 AND deleted_at IS NULL "
        "FOR    UPDATE",
        job_card_id,
    )
    if jc is None:
        return {"error": "job_card_not_found"}
    finished = finished_card_refusal(job_card_id, jc["status"], closing=False, is_admin=is_admin)
    if finished is not None:
        return finished

    # Idempotent auto-open (opt-in). Runs under the FOR UPDATE above, so
    # concurrent STARTs serialize on the JC row: the second sees the first's
    # committed open batch and reuses it instead of inserting another. This is
    # what stops start_job_card from recreating the phantom-open pile.
    if reuse_if_open:
        existing = await conn.fetchrow(
            "SELECT * FROM job_card_batch_v2 "
            "WHERE  job_card_id=$1 AND status='open' "
            "ORDER  BY batch_number DESC LIMIT 1",
            job_card_id,
        )
        if existing is not None:
            return {"opened": False, "reused": True, "batch": _serialize(existing)}

    next_number = await conn.fetchval(
        "SELECT COALESCE(MAX(batch_number), 0) + 1 FROM job_card_batch_v2 "
        "WHERE  job_card_id=$1",
        job_card_id,
    )
    if batch_date is None:
        batch_date = await conn.fetchval("SELECT CURRENT_DATE")

    opened_at_ist = ist_now_text()
    # Operator-typed free-text name; blank → NULL (UI falls back to "Batch N").
    label = (batch_label or "").strip() or None

    async def _insert():
        return await conn.fetchrow(
            """
            INSERT INTO job_card_batch_v2 (
                batch_id, job_card_id, batch_number, batch_label, batch_date,
                planned_qty_kg, input_qty_kg, status, notes,
                opened_at_ist
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, 'open', $8, $9)
            RETURNING *
            """,
            new_short_time_id(),
            job_card_id, next_number, label, batch_date,
            planned_qty_kg, input_qty_kg, notes,
            opened_at_ist,
        )
    try:
        row = await insert_with_pk_retry(conn, _insert)
    except UniqueViolationError as exc:
        # Stage 2 dropped uq_*_one_open and (jc, phase_date) UNIQUE,
        # so neither "already open" nor "same-day" violations are
        # expected anymore. The matcher stays defensive so an
        # unmigrated DB or a future re-introduced constraint surfaces
        # a useful message instead of a raw 500.
        constraint = getattr(exc, "constraint_name", "") or ""
        if "one_open" in constraint:
            return {"error": "batch_already_open",
                    "message": "Multi-open is enabled but a legacy "
                               "constraint refused the insert — apply "
                               "migration 038."}
        if "batch_date" in constraint or "phase_date" in constraint:
            return {"error": "batch_date_taken",
                    "batch_date": batch_date.isoformat() if batch_date else None,
                    "message": f"A batch already exists for {batch_date} "
                               "(unexpected after migration 038)."}
        if "batch_number" in constraint or "phase_number" in constraint:
            return {"error": "batch_number_taken",
                    "batch_number": next_number,
                    "message": "A concurrent /batches/open claimed this number."}
        raise
    return {"opened": True, "batch": _serialize(row)}


# ---------------------------------------------------------------------------
# Close batch (the heavy one - all side effects in one txn)
# ---------------------------------------------------------------------------

async def close_batch(conn, *, batch_id: int,
                      job_card_id: int | None = None,
                      produced_qty_kg: float,
                      output_kind: str | None = None,
                      output_uom: str | None = None,
                      output_qty_units: float | None = None,
                      yield_pct: float | None = None,
                      rm_consumed_kg: float = 0.0,
                      extra_give_away_qty: float = 0.0,
                      # Stage 2 per-batch summary fields (all optional —
                      # the UI fills them from the live accounting
                      # snapshot on close).
                      input_qty_kg: float | None = None,
                      process_loss_kg: float | None = None,
                      control_sample_kg: float | None = None,
                      is_balanced: bool | None = None,
                      balance_difference_qty: float | None = None,
                      closure_remarks: str | None = None,
                      # Stage 3 final: operator-controlled partial
                      # dispatch on close.  None → dispatch the full
                      # produced_qty_kg (legacy behaviour).  A number →
                      # only that much flows to the next JC; the rest
                      # stays at this JC's stage.
                      dispatch_qty_kg: float | None = None,
                      notes: str | None = None,
                      # Balance lock: an unbalanced batch may not close. The UI
                      # passes is_balanced from the live accounting (per-BOM
                      # tolerance). allow_unbalanced=True is the admin /
                      # floor-manager override (the route requires a reason).
                      allow_unbalanced: bool = False,
                      closed_by: str | None = None,
                      # Why an admin / floor manager closed it unbalanced —
                      # recorded as a 'deviation' remark on the card.
                      override_reason: str | None = None) -> dict:
    """Close a batch and propagate its produced qty downstream in one txn.

    Side effects:
      1. UPDATE job_card_batch_v2 -> status='closed', produced_qty_kg,
         extra_give_away_qty, closed_at, closed_by, ended_at.
      2. INSERT job_card_output_v2 tagged with batch_id (so the output
         row carries the batch context for daily reporting).
      3. If the parent JC has a next_job_card_id, INSERT a row in
         job_card_partial_dispatch_v2 (batch-tagged) and update both
         sides' running totals: this JC's dispatched_to_next_kg and the
         downstream JC's carried_qty_kg.
      4. If the downstream JC is locked with reason='awaiting_previous_stage',
         flip is_locked=FALSE, status='unlocked', locked_reason=NULL so
         the downstream floor can start work on what just arrived.

    B9 C2 fix: SELECT batch ... FOR UPDATE locks the batch row, so two
    concurrent close calls cannot both pass the status='open' check and
    double-write the dispatch / running totals.

    B9 H1: when `job_card_id` is supplied (by the router from the path),
    we assert it matches batch.job_card_id - prevents tenancy spoofing
    via cross-JC batch URLs.

    B9 H2: yield_pct is clamped to _YIELD_PCT_MAX so an operator typo
    (rm_consumed_kg≈0.001) cannot overflow NUMERIC(6,3).

    B9 H3: batch notes are APPENDED on close (not overwritten) so a
    note recorded at /batches/open survives /batches/close. The output row
    gets the close-specific notes verbatim.
    """
    # B9 C2: lock the batch row before any reads. _lock_check_via_batch
    # SELECTs job_card_id (no lock); we re-SELECT the batch here with
    # FOR UPDATE to serialise close attempts.
    lock_err_jc = await _lock_check_via_batch(conn, batch_id)
    if isinstance(lock_err_jc, dict):
        return lock_err_jc
    resolved_jc_id = lock_err_jc  # parent JC id resolved via the batch row

    # B9 H1: enforce path-vs-row consistency before doing any work.
    if job_card_id is not None and job_card_id != resolved_jc_id:
        return {
            "error": "batch_jc_mismatch",
            "path_job_card_id": job_card_id,
            "batch_job_card_id": resolved_jc_id,
            "message": (
                "The batch belongs to a different job card than the URL path. "
                "Use the correct {job_card_id}/{batch_id} pair."
            ),
        }

    if produced_qty_kg is None or produced_qty_kg < 0:
        return {
            "error": "invalid_produced_qty",
            "message": "produced_qty_kg must be >= 0",
        }

    # The card's box lock BEFORE the batch row, the order every box write takes
    # them (sfg_box_service): the batch's box total read below can't change
    # under this close, and a box write can't deadlock against it.
    await conn.execute("SELECT pg_advisory_xact_lock($1)", resolved_jc_id)

    batch = await conn.fetchrow(
        "SELECT batch_id, job_card_id, batch_number, status, notes "
        "FROM   job_card_batch_v2 WHERE batch_id=$1 "
        "FOR    UPDATE",
        batch_id,
    )
    if batch is None:
        return {"error": "batch_not_found"}
    if batch["status"] != 'open':
        return {
            "error":  "batch_not_open",
            "status": batch["status"],
            "message": f"Cannot close a batch in status '{batch['status']}'.",
        }

    jc = await conn.fetchrow(
        """
        SELECT job_card_id, next_job_card_id, output_kind, uom, status,
               dispatched_to_next_kg,
               entity, output_code, fg_sku_name,
               -- The next stage still live? A cancelled one must not be fed.
               (SELECT n.deleted_at IS NULL FROM job_card_v2 n
                 WHERE n.job_card_id = job_card_v2.next_job_card_id) AS next_live
        FROM   job_card_v2
        WHERE  job_card_id=$1 AND deleted_at IS NULL
        FOR    UPDATE
        """,
        resolved_jc_id,
    )
    if jc is None:
        return {"error": "job_card_not_found"}
    finished = finished_card_refusal(resolved_jc_id, jc["status"], closing=True)
    if finished is not None:
        return finished

    # FG kg comes from the batch's boxes once it has any (fg_from_boxes): the
    # boxes are what was made, whatever figure the caller typed — this covers
    # POST /batches/{id}/close as well as /outputs. The saved accounting must
    # have balanced on that same figure, or the batch is saved again first.
    from app.modules.production.services import fg_from_boxes as _fgb
    if (jc["output_kind"] or "").upper() in _fgb.BOXING_KINDS:
        boxed = await _fgb.live_boxes(conn, batch_id)
        if boxed is not None:
            stale = await _fgb.stale_accounting(conn, job_card_id=resolved_jc_id,
                                                batch_id=batch_id, box_kg=boxed["kg"])
            if stale is not None:
                return stale
            produced_qty_kg = boxed["kg"]

    # B9 H2: validate yield BEFORE destructive writes so the txn doesn't
    # roll back mid-flight on a typo.
    if rm_consumed_kg and rm_consumed_kg > 0 and yield_pct is None:
        raw_yield = (produced_qty_kg / rm_consumed_kg) * 100
        if raw_yield > _YIELD_PCT_MAX:
            return {
                "error": "yield_unreasonable",
                "computed_yield_pct": raw_yield,
                "produced_qty_kg":    produced_qty_kg,
                "rm_consumed_kg":     rm_consumed_kg,
                "message": (
                    f"Computed yield {raw_yield:.2f}% exceeds the storage "
                    f"limit ({_YIELD_PCT_MAX}%). Double-check that "
                    "produced_qty_kg and rm_consumed_kg are in the same "
                    "UOM (kg, not grams)."
                ),
            }
        yield_pct = round(raw_yield, 3)

    # ── BALANCE LOCK (R9 at batch level) ──────────────────────────────────
    # An unbalanced batch may NOT close, judged on the saved per-batch
    # accounting (the same source complete_job_card checks, against the
    # BOM's tolerance); the screen's verdict counts only when nothing is
    # saved yet. `allow_unbalanced` is the admin / floor-manager override
    # (the route requires a reason); it is recorded on the card below.
    from app.modules.production.services import balance_override as _bo
    refusal, unbalanced_override = await _bo.batch_balance_check(
        conn, job_card_id=resolved_jc_id, batch_id=batch_id,
        batch_number=batch["batch_number"], ui_is_balanced=is_balanced,
        ui_difference_kg=balance_difference_qty, allow_unbalanced=allow_unbalanced,
    )
    if refusal is not None:
        return refusal

    # What the card already sent on (a Dispatch while this batch was open): its
    # output can't drop below that, and the auto-dispatch below sends only what
    # is left, so the same kg can't go twice.
    dispatched = float(jc["dispatched_to_next_kg"] or 0)
    other_kg: float | None = None
    if dispatched > SEND_ON_EPS_KG:
        other_kg = await output_of_other_batches_kg(conn, resolved_jc_id, batch_id)
        below = output_below_dispatched_refusal(resolved_jc_id, dispatched=dispatched,
                                                other_kg=other_kg, batch_kg=produced_qty_kg)
        if below is not None:
            return below

    # ── 1. Close the batch row. Notes APPEND, not replace.
    # Stage 2: also writes the per-batch accounting summary + IST
    # timestamp literals.  When the caller doesn't pass a summary
    # field, COALESCE leaves the existing column value alone (open
    # batches normally have NULL summary fields).
    closed_at_ist_text = ist_now_text()
    updated_batch = await conn.fetchrow(
        """
        UPDATE job_card_batch_v2
           SET status                 = 'closed',
               produced_qty_kg        = $2,
               extra_give_away_qty    = $3,
               ended_at               = NOW(),
               closed_at              = NOW(),
               closed_by              = $4,
               notes                  = CASE
                                          WHEN $5::text IS NULL THEN notes
                                          WHEN notes IS NULL    THEN $5
                                          ELSE notes || E'\n' || $5
                                        END,
               input_qty_kg           = COALESCE($6, input_qty_kg),
               fg_actual_kg           = COALESCE($7, fg_actual_kg),
               fg_actual_units        = COALESCE($8, fg_actual_units),
               process_loss_kg        = COALESCE($9, process_loss_kg),
               control_sample_kg      = COALESCE($10, control_sample_kg),
               is_balanced            = COALESCE($11, is_balanced),
               balance_difference_qty = COALESCE($12, balance_difference_qty),
               closure_remarks        = COALESCE($13, closure_remarks),
               closed_at_ist          = $14,
               ended_at_ist           = $14
         WHERE batch_id = $1
        RETURNING *
        """,
        batch_id,
        produced_qty_kg, extra_give_away_qty, closed_by, notes,
        input_qty_kg,
        produced_qty_kg,                # fg_actual_kg mirrors produced
        output_qty_units,               # fg_actual_units
        process_loss_kg,
        control_sample_kg,
        is_balanced,
        balance_difference_qty,
        closure_remarks,
        closed_at_ist_text,
    )

    # ── 2. Record the output row, tagged with batch_id. yield_pct was
    # validated above before any destructive write.
    # output_id is the 8-digit time-based BIGINT PK, supplied by the app
    # (column is NOT NULL with no DB-side default) and retried on
    # collision via insert_with_pk_retry — same pattern record_output()
    # uses in services/job_card_v2.py.
    #
    # UPSERT, not plain INSERT (migration 092). close_batch is the SECOND
    # writer of job_card_output_v2 — the Accounting record is the first — and
    # this table used to be append-only, which is exactly why production
    # accumulated 453 duplicate (job_card_id, batch_id) groups. 092 collapses
    # those and pins one live row per batch with a partial unique index, so a
    # bare INSERT here would raise UniqueViolationError the moment a batch that
    # already has an accounting record is closed. insert_with_pk_retry only
    # swallows *_pkey violations (core/helpers.py:103) and re-raises everything
    # else, so that would abort the whole close transaction — batch close,
    # auto-dispatch and downstream unlock all rolled back.
    #
    # The inference clause MUST repeat `WHERE deleted_at IS NULL`: Postgres will
    # not match a partial index without its predicate.
    #
    # Who wins the numbers: close_batch is authoritative for produced_qty_kg,
    # because closing the batch is the act that states what was made. `notes`
    # is COALESCEd so a close that passes no note does not wipe one the
    # accounting record already wrote.
    resolved_output_kind = output_kind or jc["output_kind"] or 'SFG'

    async def _insert_output_row():
        return await conn.fetchrow(
            """
            INSERT INTO job_card_output_v2 (
                output_id,
                job_card_id, batch_id, rm_consumed_kg, output_qty_kg,
                output_qty_units, output_kind, uom, yield_pct,
                notes, recorded_by, process_loss_kg
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                      COALESCE($12, 0))
            ON CONFLICT (job_card_id, COALESCE(batch_id, 0))
                WHERE deleted_at IS NULL
            DO UPDATE SET
                rm_consumed_kg   = EXCLUDED.rm_consumed_kg,
                output_qty_kg    = EXCLUDED.output_qty_kg,
                output_qty_units = EXCLUDED.output_qty_units,
                output_kind      = EXCLUDED.output_kind,
                uom              = EXCLUDED.uom,
                yield_pct        = EXCLUDED.yield_pct,
                notes            = COALESCE(EXCLUDED.notes, job_card_output_v2.notes),
                recorded_by      = EXCLUDED.recorded_by,
                process_loss_kg  = COALESCE($12, job_card_output_v2.process_loss_kg)
            RETURNING *
            """,
            new_short_time_id(),
            resolved_jc_id, batch_id, rm_consumed_kg, produced_qty_kg,
            output_qty_units, resolved_output_kind,
            output_uom or jc["uom"],
            yield_pct, notes, closed_by,
            # Mirror the value we wrote into job_card_batch_v2 above so the
            # sibling output detail row agrees with the batch row.
            #
            # Passed RAW, not `or 0`. On the completion POST the client sends no
            # process_loss_kg at all, so this is None -- and `or 0` turned that
            # into a real 0 that overwrote the figure the operator's own save had
            # stored moments earlier, blanking the Process Loss field. The
            # statement COALESCEs instead: NULL keeps the stored value on a
            # re-save and becomes 0 only on a genuine INSERT, where migration
            # 026's NOT NULL requires it. A typed 0.0 still writes 0, which
            # `or 0` could not distinguish from "unset".
            process_loss_kg,
        )
    output_row = await insert_with_pk_retry(conn, _insert_output_row)

    # ── 3. Dispatch downstream (only when there's a next JC and qty > 0).
    # Stage 3: partial dispatch.  When the caller passes
    # `dispatch_qty_kg`, clamp to [0, produced_qty_kg] and ship only
    # that.  The remainder stays at this JC's stage and can be
    # dispatched later via /dispatch-to-next or a subsequent batch's
    # close.  Legacy callers (None) keep the full-amount auto-dispatch.
    # Either way no more than the card's output minus what it already
    # sent on (kg_left_to_send) goes.
    if dispatch_qty_kg is None:
        effective_dispatch = produced_qty_kg
    else:
        effective_dispatch = max(0.0, min(float(dispatch_qty_kg), produced_qty_kg))
    already_sent = False
    if other_kg is not None:
        left = kg_left_to_send(other_kg + produced_qty_kg, dispatched)
        if left < effective_dispatch - SEND_ON_EPS_KG:
            already_sent, effective_dispatch = True, left

    dispatch_row = None
    downstream_unlocked = False
    wip_batch_id = None  # Slice 5: set when the dispatch materialises WIP stock
    # A cancelled next stage is skipped: the batch still closes and the output
    # stays at this stage (it used to be dispatched into the dead card and the
    # unlock below flipped that card back to 'unlocked').
    next_live = jc.get("next_live") is not False
    if jc["next_job_card_id"] is not None and next_live and effective_dispatch > 0:
        # Units mirror the qty ratio so downstream sees a coherent
        # pair (qty_kg, qty_units).  When the operator splits the
        # batch we proportionally split the units.
        if (output_qty_units is not None
                and produced_qty_kg
                and produced_qty_kg > 0):
            effective_dispatch_units = (
                float(output_qty_units) * (effective_dispatch / produced_qty_kg)
            )
        else:
            effective_dispatch_units = output_qty_units

        if already_sent:
            note_suffix = (f"Auto-dispatch on batch {batch['batch_number']} close "
                           f"({effective_dispatch:.3f} of {produced_qty_kg:.3f} kg; the rest "
                           "was already sent on)")
        elif dispatch_qty_kg is not None and effective_dispatch != produced_qty_kg:
            note_suffix = (f"Partial dispatch ({effective_dispatch:.3f} of "
                           f"{produced_qty_kg:.3f} kg)")
        else:
            note_suffix = f"Auto-dispatch on batch {batch['batch_number']} close"

        # Migration 019 dropped BIGSERIAL on dispatch_id — ids are now
        # app-supplied via new_short_time_id() with the same PK-retry
        # pattern as record_output / open_batch above. Without this
        # wrapper, the INSERT sends NULL into a NOT NULL column and 500s
        # with NotNullViolationError on dispatch_id.
        async def _insert_dispatch():
            return await conn.fetchrow(
                """
                INSERT INTO job_card_partial_dispatch_v2 (
                    dispatch_id,
                    from_job_card_id, to_job_card_id, qty_kg, qty_units,
                    dispatched_by, batch_id,
                    notes
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                RETURNING *
                """,
                new_short_time_id(),
                resolved_jc_id, jc["next_job_card_id"], effective_dispatch,
                effective_dispatch_units, closed_by, batch_id,
                note_suffix,
            )
        dispatch_row = await insert_with_pk_retry(conn, _insert_dispatch)
        await conn.execute(
            "UPDATE job_card_v2 SET dispatched_to_next_kg = "
            "dispatched_to_next_kg + $2 WHERE job_card_id=$1",
            resolved_jc_id, effective_dispatch,
        )
        await conn.execute(
            "UPDATE job_card_v2 SET carried_qty_kg = "
            "carried_qty_kg + $2 WHERE job_card_id=$1",
            jc["next_job_card_id"], effective_dispatch,
        )
        # Unlock the downstream JC if it was awaiting this material.
        unlock_result = await conn.execute(
            """
            UPDATE job_card_v2
               SET is_locked     = FALSE,
                   status        = 'unlocked',
                   locked_reason = NULL
             WHERE job_card_id   = $1
               AND is_locked     = TRUE
               AND locked_reason = 'awaiting_previous_stage'
               AND deleted_at IS NULL
            """,
            jc["next_job_card_id"],
        )
        # asyncpg returns 'UPDATE <count>' - we just need the boolean.
        downstream_unlocked = "UPDATE 0" not in (unlock_result or "")

        # Slice 5: materialise the dispatched SFG once per dispatch — a WIP
        # inventory_batch + a synthetic SFG consumption on the consumer +
        # a floor_movement. Only for a Create-WIP producer (output_kind SFG/WIP);
        # a terminal FG stage has next_job_card_id NULL so never reaches here.
        if (resolved_output_kind or "").upper() in ('SFG', 'WIP'):
            from app.modules.production.services.job_card_v2 import materialise_wip_dispatch
            wip_batch_id = await materialise_wip_dispatch(
                conn,
                producer_job_card_id=resolved_jc_id,
                consumer_job_card_id=jc["next_job_card_id"],
                sfg_code=jc["output_code"], fg_sku_name=jc["fg_sku_name"],
                qty_kg=effective_dispatch,
                dispatch_id=dispatch_row["dispatch_id"] if dispatch_row else None,
                entity=jc["entity"], recorded_by=closed_by,
            )

    if unbalanced_override is not None:
        await _bo.record_override_remark(
            conn, job_card_id=resolved_jc_id, recorded_by=closed_by,
            content=_bo.override_remark(
                unbalanced_override["difference_kg"], unbalanced_override["allowed_kg"],
                _bo.clean_reason(override_reason), what=f"Batch {batch['batch_number']}",
                action="closed"),
        )

    # The batch's printed SFG boxes have gone on with its output: DISPATCHED.
    from app.modules.production.services.sfg_box_service import sync_dispatched_boxes
    await sync_dispatched_boxes(conn, resolved_jc_id)

    return {
        "closed":              True,
        "batch":               _serialize(updated_batch),
        "output":              _serialize(output_row),
        "dispatch":            _serialize(dispatch_row) if dispatch_row else None,
        "downstream_unlocked": downstream_unlocked,
        # The card that can now start: the NEXT card, never this batch's own
        # card. The unlock notice is addressed from this id.
        "unlocked_job_card_id": jc["next_job_card_id"] if downstream_unlocked else None,
        "wip_batch_id":        wip_batch_id,
    }


async def _lock_check_via_batch(conn, batch_id: int):
    """Resolve batch_id -> parent job_card_id and run assert_not_locked.
    Returns the job_card_id (int) on success or the lock-error dict on
    refusal. Returning the JC id avoids a second SELECT in close_batch /
    cancel_batch paths.
    """
    jc_id = await conn.fetchval(
        "SELECT job_card_id FROM job_card_batch_v2 WHERE batch_id=$1",
        batch_id,
    )
    if jc_id is None:
        return {"error": "batch_not_found"}
    lock_err = await assert_not_locked(conn, jc_id)
    if lock_err:
        return lock_err
    return jc_id


# ---------------------------------------------------------------------------
# List batches
# ---------------------------------------------------------------------------

async def list_batches(conn, job_card_id: int) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT b.*
        FROM job_card_batch_v2 b
        WHERE  b.job_card_id=$1
        ORDER  BY b.batch_number
        """,
        job_card_id,
    )
    return [_serialize(r) for r in rows]


# ---------------------------------------------------------------------------
# Rename batch (072 — set the operator-typed free-text batch label)
# ---------------------------------------------------------------------------

async def rename_batch(conn, *, batch_id: int,
                       job_card_id: int | None = None,
                       batch_label: str | None = None,
                       changed_by: str | None = None) -> dict:
    """Set/clear a batch's free-text label (the name shown instead of
    "Batch <number>"). Cosmetic only — batch_number stays the internal key —
    so any status is renamable; blank clears it back to the numbered fallback.
    """
    lock_err_jc = await _lock_check_via_batch(conn, batch_id)
    if isinstance(lock_err_jc, dict):
        return lock_err_jc
    resolved_jc_id = lock_err_jc
    if job_card_id is not None and job_card_id != resolved_jc_id:
        return {
            "error": "batch_jc_mismatch",
            "path_job_card_id": job_card_id,
            "batch_job_card_id": resolved_jc_id,
            "message": "The batch belongs to a different job card than the URL path.",
        }

    label = (batch_label or "").strip() or None
    old_label = await conn.fetchval(
        "SELECT batch_label FROM job_card_batch_v2 WHERE batch_id=$1", batch_id,
    )
    row = await conn.fetchrow(
        "UPDATE job_card_batch_v2 SET batch_label=$2 WHERE batch_id=$1 RETURNING *",
        batch_id, label,
    )
    if row is None:
        return {"error": "batch_not_found"}
    # Audit the batch-name change against the parent JC (drives the FE red marker).
    if changed_by:
        from app.modules.production.services.amendment_service import log_amendment
        await log_amendment(
            conn, record_id=str(resolved_jc_id), record_type="job_card",
            field_name=f"batch:{batch_id}.batch_label",
            previous_value=old_label, new_value=label,
            changed_by=changed_by, reason="batch rename",
        )
    return {"renamed": True, "batch": _serialize(row)}


# ---------------------------------------------------------------------------
# Cancel batch
# ---------------------------------------------------------------------------

async def cancel_batch(conn, *, batch_id: int,
                       job_card_id: int | None = None,
                       reason: str | None = None,
                       cancelled_by: str | None = None) -> dict:
    """Mark a batch 'cancelled'. Refused when output / dispatch / shift
    rows already reference it - cancellation only makes sense for an
    empty batch (e.g., one opened by mistake).

    B9 H1 + M3 fix:
      * Path-vs-row tenancy check when job_card_id is supplied.
      * closed_at / closed_by left NULL on a cancelled row (those
        columns are reserved for `status='closed'` only). ended_at
        carries the cancel timestamp - the chk_jcphase_ended_at_when_
        terminal constraint requires that. Daily-summary queries
        filtering `WHERE closed_at IS NOT NULL` will correctly skip
        cancellations.
    """
    lock_err_jc = await _lock_check_via_batch(conn, batch_id)
    if isinstance(lock_err_jc, dict):
        return lock_err_jc
    resolved_jc_id = lock_err_jc

    if job_card_id is not None and job_card_id != resolved_jc_id:
        return {
            "error": "batch_jc_mismatch",
            "path_job_card_id": job_card_id,
            "batch_job_card_id": resolved_jc_id,
            "message": (
                "The batch belongs to a different job card than the URL path."
            ),
        }

    batch = await conn.fetchrow(
        "SELECT batch_id, status FROM job_card_batch_v2 WHERE batch_id=$1 "
        "FOR    UPDATE",
        batch_id,
    )
    if batch is None:
        return {"error": "batch_not_found"}
    if batch["status"] != 'open':
        return {
            "error": "batch_not_open",
            "status": batch["status"],
            "message": "Only open batches can be cancelled.",
        }

    # B9 M1: independent EXISTS clauses so each short-circuits on first
    # match rather than running all three branches.
    attached = await conn.fetchval(
        """
        SELECT EXISTS (SELECT 1 FROM job_card_output_v2          WHERE batch_id=$1 AND deleted_at IS NULL)
            OR EXISTS (SELECT 1 FROM job_card_partial_dispatch_v2 WHERE batch_id=$1)
            OR EXISTS (SELECT 1 FROM job_card_shift_log_v2        WHERE batch_id=$1)
        """,
        batch_id,
    )
    if attached:
        return {
            "error": "batch_has_attached_rows",
            "message": (
                "Batch has output / dispatch / shift rows attached - "
                "cancel is only allowed on empty batches."
            ),
        }
    # Its boxes ARE its output (fg_from_boxes); a cancelled batch would strand
    # them — there is no way to cancel a box.
    from app.modules.production.services import fg_from_boxes as _fgb
    boxed = await _fgb.live_boxes(conn, batch_id)
    if boxed is not None:
        return {
            "error": "batch_has_attached_rows",
            "message": (f"Batch has {boxed['boxes']} box(es) on Boxes printing — move them "
                        "to another batch before cancelling it."),
        }

    row = await conn.fetchrow(
        """
        UPDATE job_card_batch_v2
           SET status    = 'cancelled',
               ended_at  = COALESCE(ended_at, NOW()),
               notes     = CASE
                             WHEN $2::text IS NULL THEN
                               CASE WHEN notes IS NULL THEN 'Cancelled.'
                                    ELSE notes || E'\nCancelled.' END
                             ELSE
                               CASE WHEN notes IS NULL THEN 'Cancelled: ' || $2
                                    ELSE notes || E'\nCancelled: ' || $2 END
                           END
         WHERE batch_id = $1
        RETURNING *
        """,
        batch_id, reason,
    )
    return {"cancelled": True, "batch": _serialize(row)}
