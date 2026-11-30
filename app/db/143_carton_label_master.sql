-- 143_carton_label_master.sql — per-article data for customer carton stickers.
--
-- WHAT: one row per (customer, article) holding what a shipper-carton sticker
-- prints and the ERP does not otherwise know: the name as printed, pack size,
-- packets per carton, MRP, shelf life in months, and — for the imported dried
-- fruit — importer, importer FSSAI licence, country of origin and EAN-13.
--
-- WHY: DMart (Avenue Supermarts) cartons carry MRP x packets, net weight and a
-- use-by date. all_sku has no MRP, bom_header.shelf_life_days disagrees with
-- the stickers actually printed (roasted seeds 180 d in the BOM, 9 months on
-- the sticker), and the old `products` table (Feb 2026) has stale MRPs. The
-- job card's packaging (FG) card prints these stickers from this table; the
-- Production -> Carton Labels screen maintains it.
--
-- READ BY  GET  /api/v1/production/carton-labels/job-card/{id}   (job_cards view)
--          GET  /api/v1/production/carton-labels                 (carton_labels view)
-- WRITTEN  POST /api/v1/production/carton-labels                 (carton_labels create)
--          PATCH /api/v1/production/carton-labels/{label_id}     (carton_labels update)
-- CARTONS  POST /api/v1/production/carton-labels/job-card/{id}/cartons mints one
--          sfg_box row ('fg') per sticker, its QR the carton id (box_printing create).
--
-- fg_sku_name is stored already normalised by the API (app.core.helpers.
-- normalise_key: NBSP / zero-width / doubled spaces folded), so the unique index
-- needs only lower(). Rows are never deleted: is_active = FALSE retires one.
--
-- SEED: the 16 articles in the BarTender files supplied on 30 Nov 2026
-- (Downloads\dmart labels): 12 DMart-brand stickers (Healthy Choice, Premia
-- Prunes) and 4 imported dried-fruit stickers. MRP and shelf life are as printed
-- on those files, and the importer text is copied verbatim (typos included);
-- edit any of it on the screen, not here.
--
-- DEPLOY: run BEFORE the backend that reads it (the job-card endpoint answers
-- 500 without the table) — the permission rows likewise, or the screen 403s for
-- every non-admin. Idempotent: CREATE ... IF NOT EXISTS, NOT EXISTS guards on
-- every INSERT, so a re-run changes nothing and never overwrites an edited row.

BEGIN;

-- ── 1. Table ─────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS carton_label_master (
    label_id            BIGSERIAL PRIMARY KEY,
    customer_key        TEXT NOT NULL DEFAULT 'dmart',
    fg_sku_name         TEXT NOT NULL,
    label_format        TEXT NOT NULL,
    name_on_label       TEXT NOT NULL,
    pack_size_g         NUMERIC(10,2) NOT NULL,
    packets_per_carton  INTEGER NOT NULL,
    mrp                 NUMERIC(10,2),
    shelf_life_months   INTEGER NOT NULL,
    importer_name       TEXT,
    importer_address    TEXT,
    importer_fssai      TEXT,
    country_of_origin   TEXT,
    ean_code            TEXT,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by          TEXT,
    CONSTRAINT ck_carton_label_customer  CHECK (customer_key IN ('dmart')),
    CONSTRAINT ck_carton_label_format    CHECK (label_format IN ('dmart_brand', 'imported')),
    CONSTRAINT ck_carton_label_name      CHECK (btrim(fg_sku_name) <> '' AND btrim(name_on_label) <> ''),
    CONSTRAINT ck_carton_label_pack      CHECK (pack_size_g > 0),
    CONSTRAINT ck_carton_label_packets   CHECK (packets_per_carton BETWEEN 1 AND 1000),
    CONSTRAINT ck_carton_label_mrp       CHECK (mrp IS NULL OR mrp > 0),
    -- The DMart-brand sticker prints "M.R.P. ... Each x N packets": no MRP, no sticker.
    CONSTRAINT ck_carton_label_mrp_brand CHECK (label_format <> 'dmart_brand' OR mrp IS NOT NULL),
    CONSTRAINT ck_carton_label_shelf     CHECK (shelf_life_months BETWEEN 1 AND 60),
    CONSTRAINT ck_carton_label_ean       CHECK (ean_code IS NULL OR ean_code ~ '^[0-9]{13}$')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_carton_label_article
    ON carton_label_master (customer_key, lower(fg_sku_name));

-- Each printed carton is a box: sfg_box item_type 'fg' (the kind 067 made room
-- for), stage_bucket 'Packing', its QR the carton id. The packing date typed at
-- print is kept with it so a reprint prints the same use-by. Nullable, no
-- default: a metadata-only change, no table rewrite.
ALTER TABLE sfg_box ADD COLUMN IF NOT EXISTS packed_on DATE;

-- ── 2. Permission catalog (NULL-safe NOT EXISTS, as 095 / 139) ───────────────
INSERT INTO auth_permission (module, sub_module, sub_sub_module, action, description)
SELECT v.module, v.sub_module, v.sub_sub_module, v.action, v.description
  FROM (VALUES
      ('production', 'carton_labels', NULL::text, 'view',
       'See the carton label master (Production -> Carton Labels)'),
      ('production', 'carton_labels', NULL::text, 'create',
       'Add an article to the carton label master'),
      ('production', 'carton_labels', NULL::text, 'update',
       'Edit a carton label master row: MRP, shelf life, packets, importer, EAN, active')
  ) AS v(module, sub_module, sub_sub_module, action, description)
 WHERE NOT EXISTS (
     SELECT 1
       FROM auth_permission p
      WHERE p.module         = v.module
        AND p.sub_module     IS NOT DISTINCT FROM v.sub_module
        AND p.sub_sub_module IS NOT DISTINCT FROM v.sub_sub_module
        AND p.action         = v.action
 )
ON CONFLICT (module, sub_module, sub_sub_module, action) DO NOTHING;

-- ── 3. Grants: admin only. Give other roles these in Roles & Permissions. ────
INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r, auth_permission p
 WHERE r.role_name = 'admin'
   AND p.module = 'production'
   AND p.sub_module = 'carton_labels'
   AND p.sub_sub_module IS NULL
   AND p.action IN ('view', 'create', 'update')
ON CONFLICT DO NOTHING;

-- ── 4. Seed from the BarTender files (30 Nov 2026) ───────────────────────────
INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g,
        packets_per_carton, mrp, shelf_life_months, importer_name,
        importer_address, importer_fssai, country_of_origin, ean_code, updated_by)
SELECT 'dmart', v.fg_sku_name, v.label_format, v.name_on_label, v.pack_size_g,
       v.packets_per_carton, v.mrp, v.shelf_life_months, v.importer_name,
       v.importer_address, v.importer_fssai, v.country_of_origin, v.ean_code,
       'migration 143'
  FROM (VALUES
      ('Healthy Choice 5 in 1 Seeds Mix 200gm',            'dmart_brand', 'HEALTHY CHOICE 5-IN-1 SEEDS MIX - 200 g',         200::numeric, 50, 180.00::numeric, 9, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text),
      ('Healthy Choice Chia Seeds 200 g',                  'dmart_brand', 'HEALTHY CHOICE CHIA SEEDS - 200 g',               200, 50, 150.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Pumpkin Seeds 100 g',       'dmart_brand', 'HEALTHY CHOICE ROASTED PUMPKIN SEEDS - 100 g',    100, 50, 150.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Pumpkin Seeds 200 g',       'dmart_brand', 'HEALTHY CHOICE PUMPKIN SEEDS - 200 g',            200, 50, 205.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Sunflower Seeds 100 g',     'dmart_brand', 'HEALTHY CHOICE ROASTED SUNFLOWER SEEDS - 100 g',  100, 50,  50.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Sunflower Seeds 200 g',     'dmart_brand', 'HEALTHY CHOICE ROASTED SUNFLOWER SEEDS - 200 g',  200, 50, 100.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Watermelon Seeds 100 g',    'dmart_brand', 'HEALTHY CHOICE ROASTED WATERMELON SEEDS - 100 g', 100, 50, 155.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Roasted Watermelon Seeds 200 g',    'dmart_brand', 'HEALTHY CHOICE ROASTED WATERMELON SEEDS - 200 g', 200, 50, 300.00, 9, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Unroasted Pumpkin Seeds 100 g',     'dmart_brand', 'HEALTHY CHOICE PUMPKIN SEEDS - 100 g',            100, 50, 140.00, 6, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Unroasted Sunflower Seeds 100 g',   'dmart_brand', 'HEALTHY CHOICE SUNFLOWER SEEDS - 100 g',          100, 50,  48.00, 6, NULL, NULL, NULL, NULL, NULL),
      ('Healthy Choice Unroasted Watermelon Seeds 100 g',  'dmart_brand', 'HEALTHY CHOICE WATERMELON SEEDS - 100 g',         100, 50, 150.00, 6, NULL, NULL, NULL, NULL, NULL),
      ('Premia Prunes 100gm',                              'dmart_brand', 'PREMIA PRUNES - 100 g',                           100, 50, 153.00, 6, NULL, NULL, NULL, NULL, NULL),
      ('Dried Blueberry 100gm',                            'imported',    'DRIED BLUEBERRY',                                 100, 24, NULL, 9,
           'Tajir Pvt. Ltd,', E'Adie Mansion,1st Floor ,334 Maulana Shaukat Ali\nRoad,Greater Mumbai 400007,Maharashtra', '10012022000597', 'USA', '8906064917464'),
      ('Dried Cranberry 100gm',                            'imported',    'DRIED CRANBERRY',                                 100, 24, NULL, 9,
           'Tajir Pvt. Ltd,', E'Adie Mansion,1st Floor ,334 Maulana Shaukat Ali\nRoad,Greater Mumbai 400007,Maharashtra', '10012022000597', 'USA', '8906064917501'),
      ('Sliced American Cranberry 200gm',                  'imported',    'SLICED AMERICAN CRANBERRY',                       200, 30, NULL, 9,
           'Tajir Pvt. Ltd,', E'Adie Mansion,1st Floor ,334 Maulana Shaukat Ali\nRoad,Greater Mumbai 400007,Maharashtra', '10012022000597', NULL, '8906064915019'),
      ('Abjosh (Munakka) 100gm',                           'imported',    'ABJOSH (MUNAKKA)',                                100, 50, NULL, 9,
           'JAGDISH TRADING COM.', E'SHOP NO . F-52,APMC MARKET-1,PHASE-2,\nSectore-19, masala market, vashi', '10020028000039', 'AFGHANISTAN', '8906064917747')
  ) AS v(fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
         mrp, shelf_life_months, importer_name, importer_address, importer_fssai,
         country_of_origin, ean_code)
 WHERE NOT EXISTS (
     SELECT 1 FROM carton_label_master m
      WHERE m.customer_key = 'dmart'
        AND lower(m.fg_sku_name) = lower(v.fg_sku_name)
 );

COMMIT;
