"""A batch's SFG output and process loss, per process — the FG Output breakdown.

GET / PUT /job-cards-v2/{job_card_id}/batches/{batch_id}/output-lines.

The LINES are not chosen by the operator. They are generated from the job card
(process_rules.output_template): one per SFG its process makes — per raw material
for a step that keeps materials apart, one for a step that combines them — each
named "<article> · WIP · <short forms>". The operator enters two figures a line:
the kg that came out, and the kg lost in that step. Rows are stored in
job_card_output_line_v2 (migration 158), keyed on the batch and the SFG name.

The batch's own output and process loss are NOT stored here and are not written
by this module: the screen fills its FG Actual Kg and Process Loss fields from
the totals returned, and the ordinary accounting save persists those.

    loss_kg  the sum of every line's process loss
    fg_kg    the sum of the FINAL lines' kg (the last step's), or None when the
             card ends in a packing step — then its output is the finished good
             and the lines are the steps before it.

RAW MATERIALS are the card's own RM indent lines; a card with none (a later
stage, which consumes the SFG carried in) falls back to its BOM's RM lines.
"""
from __future__ import annotations

from typing import Any, Optional

from app.modules.production.services import process_rules

_QTY_LIMIT = 100_000_000.0


def _num(v: Any) -> Optional[float]:
    return float(v) if v is not None else None


async def _card(conn, job_card_id: int, batch_id: int) -> Optional[dict]:
    row = await conn.fetchrow(
        """
        SELECT j.job_card_id, j.process_name, j.fg_sku_name, j.bom_id, j.output_kind,
               b.batch_id, b.status AS batch_status
          FROM job_card_v2 j
          JOIN job_card_batch_v2 b ON b.job_card_id = j.job_card_id AND b.batch_id = $2
         WHERE j.job_card_id = $1 AND j.deleted_at IS NULL
        """,
        job_card_id, batch_id)
    return dict(row) if row else None


async def _rm_names(conn, card: dict) -> list[str]:
    rows = await conn.fetch(
        "SELECT material_sku_name FROM job_card_rm_indent_v2 WHERE job_card_id = $1 ORDER BY rm_indent_id",
        card["job_card_id"])
    if not rows and card.get("bom_id") is not None:
        rows = await conn.fetch(
            "SELECT material_sku_name FROM bom_line WHERE bom_id = $1 AND lower(item_type) = 'rm' "
            "ORDER BY line_number", card["bom_id"])
    return [r["material_sku_name"] for r in rows if r["material_sku_name"]]


def _totals(lines: list[dict]) -> dict[str, Any]:
    loss = sum(float(l["process_loss_kg"] or 0) for l in lines)
    finals = [l for l in lines if l["is_final"]]
    entered = [l for l in finals if l["sfg_kg"] is not None]
    return {
        "loss_kg": round(loss, 3),
        # None: the card's output is not an SFG (it ends in packing), or no final
        # line has a figure yet — nothing to put in FG Actual Kg.
        "fg_kg": round(sum(float(l["sfg_kg"]) for l in entered), 3) if entered else None,
        "has_final_lines": bool(finals),
    }


async def get_lines(conn, job_card_id: int, batch_id: int) -> Optional[dict]:
    """The batch's breakdown: every generated line with whatever has been saved
    for it. None when the job card or the batch (of that job card) does not exist."""
    card = await _card(conn, job_card_id, batch_id)
    if card is None:
        return None
    template = process_rules.output_template(
        card["process_name"], card["fg_sku_name"], await _rm_names(conn, card))
    saved = {r["sfg_name"]: r for r in await conn.fetch(
        "SELECT sfg_name, sfg_kg, process_loss_kg, updated_by, updated_at "
        "FROM job_card_output_line_v2 WHERE batch_id = $1", batch_id)}
    lines = []
    for t in template:
        s = saved.get(t["sfg_name"])
        lines.append({**t,
                      "sfg_kg": _num(s["sfg_kg"]) if s else None,
                      "process_loss_kg": _num(s["process_loss_kg"]) if s else None})
    return {
        "job_card_id": job_card_id, "batch_id": batch_id,
        "process_name": card["process_name"],
        "steps": process_rules.process_parts(card["process_name"]),
        "lines": lines,
        "totals": _totals(lines),
    }


def _qty(value: Any, what: str, name: str) -> tuple[Optional[float], Optional[dict]]:
    if value is None or value == "":
        return None, None
    try:
        q = round(float(value), 3)
    except (TypeError, ValueError):
        return None, {"error": "bad_qty", "message": f"{name}: {what} is not a number."}
    if q != q or q < 0 or q >= _QTY_LIMIT:
        return None, {"error": "bad_qty", "message": f"{name}: {what} must be 0 or more."}
    return q, None


async def save_lines(conn, job_card_id: int, batch_id: int, lines: list[dict], *,
                     actor: Optional[str]) -> Optional[dict]:
    """Replace the batch's breakdown with `lines` ({sfg_name, sfg_kg,
    process_loss_kg}). MUST run inside the caller's transaction.

    A line is matched to the generated ones by its SFG name; a name that is not
    one of them is refused — the names are the rule's, not the operator's. A line
    left out, or sent with both figures blank, has nothing stored. Returns the
    breakdown as get_lines does, a refusal {"error", "message"}, or None when the
    job card / batch does not exist.
    """
    card = await _card(conn, job_card_id, batch_id)
    if card is None:
        return None
    template = {t["sfg_name"]: t for t in process_rules.output_template(
        card["process_name"], card["fg_sku_name"], await _rm_names(conn, card))}
    rows = []
    seen: set[str] = set()
    for l in lines or []:
        name = str(l.get("sfg_name") or "").strip()
        t = template.get(name)
        if t is None:
            return {"error": "unknown_line",
                    "message": f"{name or 'A line'} is not one of this job card's SFG outputs. Reload and try again."}
        if name in seen:
            return {"error": "duplicate_line", "message": f"{name} appears twice."}
        seen.add(name)
        kg, bad = _qty(l.get("sfg_kg"), "SFG kg", name)
        if bad:
            return bad
        loss, bad = _qty(l.get("process_loss_kg"), "process loss", name)
        if bad:
            return bad
        if kg is None and loss is None:
            continue
        rows.append((job_card_id, batch_id, t["seq"], t["process"], t["article"], name,
                     kg, loss, bool(t["is_final"]), actor))

    await conn.execute("DELETE FROM job_card_output_line_v2 WHERE batch_id = $1", batch_id)
    if rows:
        await conn.executemany(
            "INSERT INTO job_card_output_line_v2 (job_card_id, batch_id, seq, process_name, article, "
            "sfg_name, sfg_kg, process_loss_kg, is_final, updated_by) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)", rows)
    return await get_lines(conn, job_card_id, batch_id)
