"""What is left of the job card balance rule.

Until 21 Dec 2026 a batch could not be closed, and a job card could not be
completed, while its accounting was off by more than the BOM's tolerance
(bom_header.allowed_balance_tolerance_pct) times the batch's input; an admin
or a floor manager could close it anyway with a typed reason.

That rule is gone (user's decision, 21 Dec 2026): a mismatch never stops a
batch or a job card. The accounting save still works out is_balanced and
balance_difference_qty (jc_accounting_v2.save_accounting) and the Accounting
screen shows a mismatch in colour, but nothing refuses on them and no reason is
asked for.

What stays here is the writer of a 'deviation' remark on a job card, which the
boxes code uses to note that a completed batch's FG was raised to its boxes
(fg_from_boxes.apply_raises).
"""
from __future__ import annotations

from app.core.helpers import insert_with_pk_retry, new_short_time_id


async def record_override_remark(conn, *, job_card_id: int, content: str,
                                 recorded_by: str | None) -> None:
    async def _insert():
        return await conn.fetchrow(
            """
            INSERT INTO job_card_remarks_v2
                (remark_id, job_card_id, remark_type, content, recorded_by)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING remark_id
            """,
            new_short_time_id(), job_card_id, "deviation", content, recorded_by,
        )
    await insert_with_pk_retry(conn, _insert)
