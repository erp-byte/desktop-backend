-- 154_floor_requisition_process_order.sql — a floor requisition can be raised
-- for a PROCESS ORDER LINE before its job card exists, and an issue is posted to
-- Stock Take.
--
-- WHY
--   * A job card is no longer created while its raw material is short
--     (production/services/material_check.shortage_refusal). The material still
--     has to be asked for, so the request is raised against the process order
--     line (plan_line_id) from the "Before job cards" section. When the job card
--     is made, the line's requests are attached to it (job_card_id is filled in),
--     and from then on they behave exactly as a request raised on the job card.
--   * When Stores issues a request, the issued kg is taken out of Stock Take at
--     the factory's store (a SUBTRACTION in stocktake_transactions, the mirror of
--     what Material In adds). stock_txn_id holds that posting, for audit.
--
-- WHAT CHANGES
--   job_card_id  NOT NULL -> nullable. A request has a job card, or a process
--                order line, or both (chk_floor_requisition_target).
--   plan_line_id, plan_id   the process order line a request was raised for. No
--                foreign key: these are app-supplied ids on tables whose rows a
--                plan delete removes, and the request is history that must stay.
--   stock_txn_id the Stock Take posting made when the request was issued; NULL
--                when none was (pieces, or a warehouse with no store place).
--
-- Additive: no existing row changes, every existing row satisfies the new CHECK
-- (they all have a job card). Safe to run again.

ALTER TABLE floor_requisition ALTER COLUMN job_card_id DROP NOT NULL;

ALTER TABLE floor_requisition ADD COLUMN IF NOT EXISTS plan_line_id BIGINT;
ALTER TABLE floor_requisition ADD COLUMN IF NOT EXISTS plan_id      BIGINT;
ALTER TABLE floor_requisition ADD COLUMN IF NOT EXISTS stock_txn_id BIGINT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_floor_requisition_target') THEN
        ALTER TABLE floor_requisition
            ADD CONSTRAINT chk_floor_requisition_target
            CHECK (job_card_id IS NOT NULL OR plan_line_id IS NOT NULL);
    END IF;
END
$$;

-- One open request per process order line + article, while it has no job card.
-- (uq_floor_requisition_open covers it once it does.)
CREATE UNIQUE INDEX IF NOT EXISTS uq_floor_requisition_open_line
    ON floor_requisition (plan_line_id, UPPER(BTRIM(material_sku_name)))
    WHERE status = 'raised' AND job_card_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_floor_requisition_plan_line
    ON floor_requisition (plan_line_id, raised_at DESC)
    WHERE plan_line_id IS NOT NULL;

COMMENT ON COLUMN floor_requisition.plan_line_id IS
    'The process order line this request was raised for (before its job card existed). Kept after the job card is attached.';
COMMENT ON COLUMN floor_requisition.stock_txn_id IS
    'stocktake_transactions.txn_id of the SUBTRACTION posted when Stores issued this request; NULL when nothing was posted.';
