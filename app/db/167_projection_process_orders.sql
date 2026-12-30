-- ===========================================================================
-- 167_projection_process_orders.sql
-- Process orders made against a Projection, and Link SO.
--
-- Asked for on 30 Dec 2026: SO Creation shows a Projections section; a
-- process order can be made against a projection before its SO exists, and
-- nothing prints on its job cards (box QR labels, carton stickers) and its
-- Packing card does not start until Link SO moves the order onto real SO rows.
-- Design: docs/superpowers/specs/2026-12-30-projection-process-orders-design.md
--
--   production_plan_line_v2.projection_id
--       set on a line made from a projection; kept after linking (history, and
--       the projection's ordered kg = SUM of its live lines' planned kg).
--
--   plan_line_so_link
--       what a projection line holds on each SO row once linked. A normal line
--       holds its whole qty on its SO rows and nothing records it per line
--       (so_reservation); a projection line can be partly linked, so its
--       reservation is recorded here, row by row. Linking the same SO again
--       adds to its row (the primary key).
--
-- A line is "waiting for an SO" while projection_id is set and it has no link
-- rows. Safe to run again. No BEGIN / COMMIT: the server applies it once at
-- start, in its own transaction (app/db/startup_migrations.py).
-- ===========================================================================

ALTER TABLE public.production_plan_line_v2
    ADD COLUMN IF NOT EXISTS projection_id BIGINT
        REFERENCES public.projection(projection_id);

CREATE INDEX IF NOT EXISTS ix_plan_line_projection
    ON public.production_plan_line_v2 (projection_id)
 WHERE projection_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.plan_line_so_link (
    plan_line_id       BIGINT        NOT NULL
                       REFERENCES public.production_plan_line_v2(plan_line_id) ON DELETE CASCADE,
    so_fulfillment_id  BIGINT        NOT NULL
                       REFERENCES public.so_fulfillment_v2(so_fulfillment_id),
    qty_kg             NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (qty_kg >= 0),
    qty_units          NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (qty_units >= 0),
    linked_by          TEXT,
    linked_by_user_id  INTEGER,
    linked_at          TIMESTAMPTZ   NOT NULL DEFAULT now(),
    PRIMARY KEY (plan_line_id, so_fulfillment_id)
);

-- What other lines hold on an SO row (so_reservation._ROWS_SQL) reads by row.
CREATE INDEX IF NOT EXISTS ix_plan_line_so_link_fid
    ON public.plan_line_so_link (so_fulfillment_id);
