-- 147: Material In -> Stock Take.
--
-- When Material In's Save stores a PO's boxes, the same request posts them to Stock
-- Take (stocktake_transactions), one entry per item and place
-- (app/modules/purchase/services/stock_take_sync.py).
--
-- po_box_stock_take: one row per box that is in Stock Take now, holding what it was
-- posted as. The next Save compares the PO's boxes with these rows and posts only the
-- difference, so no box is posted twice and a changed or deleted box is corrected.
-- No foreign key to po_box: a deleted box keeps its row until the next Save takes it
-- out of Stock Take.
--
-- po_stock_take_start: when this went live. Only boxes created after it are posted;
-- boxes received before are in Stock Take through the floor counts already.
--
-- Safe to run again.

CREATE TABLE IF NOT EXISTS po_box_stock_take (
    box_id            TEXT          PRIMARY KEY,
    transaction_no    TEXT          NOT NULL,
    item_name         TEXT          NOT NULL,
    material_type     TEXT          NOT NULL DEFAULT '',
    item_category     TEXT          NOT NULL DEFAULT '',
    item_subcategory  TEXT          NOT NULL DEFAULT '',
    warehouse         TEXT          NOT NULL,
    location          TEXT          NOT NULL,
    qty_kg            NUMERIC(15,3) NOT NULL CHECK (qty_kg > 0),
    -- The ADDITION this box went in with (stocktake_transactions.txn_id), for audit.
    txn_id            BIGINT,
    updated_at        TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_po_box_stock_take_txn ON po_box_stock_take (transaction_no);

CREATE TABLE IF NOT EXISTS po_stock_take_start (
    only_row    BOOLEAN     PRIMARY KEY DEFAULT TRUE CHECK (only_row),
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO po_stock_take_start (only_row) VALUES (TRUE) ON CONFLICT DO NOTHING;
