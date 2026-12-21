-- ===========================================================================
-- 156_outward.sql
-- Outward: boxes sent out against an invoice.
--
-- Asked for on 21 Dec 2026. An outward is opened with the invoice number, the
-- transport details and the weight of one empty carton. Each box is then
-- scanned: its sticker's box id (sfg_box.carton_id, e.g. 76969502-1) is looked
-- up in sfg_box for the article details, the operator types the box's gross
-- weight, and the box is saved against the invoice with
--     net weight = gross weight - empty carton weight.
--
--   outward       one row per invoice (the header)
--   outward_box   one row per scanned box
--
-- sfg_box is only READ. Nothing in it changes when a box goes out, and no
-- stock figure is read or written here.
--
-- A box goes out once: carton_id is unique across every outward, so a box
-- already saved on another invoice is refused. An invoice number has one
-- outward, whatever its spelling.
--
-- outward_box keeps its own copy of what the box was when it left (article,
-- job card, batch, the weights on its label) and of the empty carton weight
-- that was subtracted, so the row still reads the same if sfg_box or the
-- header changes later.
--
-- Permissions (module 'outward'):
--   view     see outwards and their boxes
--   create   open an outward, save and remove its boxes
-- Granted to admins only for now. The catalog insert uses the NULL-safe
-- NOT EXISTS guard from 108 (the UNIQUE treats NULL sub_module as distinct).
--
-- Run BEFORE the backend that reads these tables is deployed. Until then the
-- /api/v1/outward routes answer "not installed" and nothing else is affected.
-- Idempotent; one transaction.
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS public.outward (
    outward_id           bigint         PRIMARY KEY,          -- 8-digit app id (new_short_time_id)
    invoice_number       text           NOT NULL,
    transporter_name     text,
    vehicle_number       text           NOT NULL,
    driver_name          text,
    driver_phone         text,
    lr_number            text,
    empty_carton_weight  numeric(15,3)  NOT NULL,             -- kg, one empty carton
    created_by           text           NOT NULL,
    created_by_user_id   integer,
    created_at           timestamptz    NOT NULL DEFAULT now(),
    CONSTRAINT chk_outward_invoice CHECK (BTRIM(invoice_number) <> ''),
    CONSTRAINT chk_outward_vehicle CHECK (BTRIM(vehicle_number) <> ''),
    CONSTRAINT chk_outward_empty   CHECK (empty_carton_weight >= 0)
);

-- One outward per invoice number, whatever its spelling.
CREATE UNIQUE INDEX IF NOT EXISTS uq_outward_invoice
    ON public.outward (UPPER(BTRIM(invoice_number)));

CREATE INDEX IF NOT EXISTS ix_outward_created
    ON public.outward (created_at DESC);

CREATE TABLE IF NOT EXISTS public.outward_box (
    outward_id           bigint         NOT NULL REFERENCES public.outward (outward_id) ON DELETE CASCADE,
    carton_id            text           NOT NULL,             -- sfg_box.carton_id, the sticker's box id
    item_type            text,                                -- sfg_box.item_type: fg | sfg | rm
    article              text           NOT NULL,             -- sfg_box.fg_sku_name, else its sfg_code
    sfg_code             text,
    job_card_id          bigint,
    job_card_number      text,
    batch_code           text,
    units                integer,
    label_net_weight     numeric(15,3),                       -- sfg_box.net_weight when scanned
    label_gross_weight   numeric(15,3),                       -- sfg_box.gross_weight when scanned
    empty_carton_weight  numeric(15,3)  NOT NULL,             -- the header's, as subtracted
    gross_weight         numeric(15,3)  NOT NULL,             -- typed at the scan
    net_weight           numeric(15,3)  NOT NULL,             -- gross_weight - empty_carton_weight
    scanned_by           text           NOT NULL,
    scanned_by_user_id   integer,
    scanned_at           timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (outward_id, carton_id),
    CONSTRAINT chk_outward_box_gross CHECK (gross_weight > 0),
    CONSTRAINT chk_outward_box_net   CHECK (net_weight > 0),
    CONSTRAINT chk_outward_box_math  CHECK (net_weight = gross_weight - empty_carton_weight)
);

-- A box goes out on one invoice only.
CREATE UNIQUE INDEX IF NOT EXISTS uq_outward_box_carton
    ON public.outward_box (carton_id);

COMMENT ON TABLE public.outward IS
    'An outward: the invoice, transport details and empty carton weight its boxes are scanned against. Migration 156.';
COMMENT ON TABLE public.outward_box IS
    'A box scanned out against an outward. Article details are copied from sfg_box at the scan; net_weight = gross_weight - empty_carton_weight. Migration 156.';
COMMENT ON COLUMN public.outward.empty_carton_weight IS
    'Weight in kg of one empty carton, subtracted from each box''s gross weight.';
COMMENT ON COLUMN public.outward_box.empty_carton_weight IS
    'The outward''s empty carton weight when this box was saved.';

-- ── Permission catalog ──────────────────────────────────────────────────────
INSERT INTO auth_permission (module, sub_module, sub_sub_module, action, description)
SELECT v.module, NULL, NULL, v.action, v.description
  FROM (VALUES
      ('outward', 'view',   'See outwards and the boxes scanned against them'),
      ('outward', 'create', 'Open an outward, and save or remove its scanned boxes')
  ) AS v(module, action, description)
 WHERE NOT EXISTS (
        SELECT 1 FROM auth_permission p
         WHERE p.module = v.module
           AND p.sub_module IS NULL
           AND p.sub_sub_module IS NULL
           AND p.action = v.action);

-- ── Grants ──────────────────────────────────────────────────────────────────
-- Admins bypass check_permission; the rows make the admin matrix show them.
INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  CROSS JOIN auth_permission p
 WHERE p.module = 'outward'
   AND p.sub_module IS NULL
   AND p.sub_sub_module IS NULL
   AND r.is_admin
   AND NOT EXISTS (SELECT 1 FROM auth_role_permission x
                    WHERE x.role_id = r.role_id AND x.permission_id = p.permission_id);

COMMIT;
