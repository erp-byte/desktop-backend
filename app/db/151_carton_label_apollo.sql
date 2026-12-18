-- 151_carton_label_apollo.sql — Apollo Healthco carton stickers in the carton label master.
--
-- WHAT: lets carton_label_master (migrations 143, 144) hold Apollo Healthco's
-- carton sticker — the plain white label on Apollo's printed cartons (photo of
-- 18 Dec 2026): "ARABIAN DATES 500g", BATCH NO, PKG. DATE, EXP. DATE,
-- "NET QTY : 24 NOS* 500 = 12KG" and the veg mark. A new customer 'apollo'
-- ("APOLLO HEALTHCO LIMITED" on SOs) and a new layout 'apollo'. No new columns:
-- name, pack, packets and shelf life are 143's.
--
-- SEED: Apollo's one article in the ERP, "Apollo Life Arabian Dates 500g" (45
-- SO lines 6 Oct – 17 Dec 2026): 500 g x 24 packets, 9 months — the photo's
-- 15/12/2026 packing date prints 14/09/2027 as the expiry. Edit it on
-- Production -> Carton Labels, not here.
--
-- DEPLOY: before or with the backend that knows 'apollo' (until then an Apollo
-- save answers 503 naming this file). Idempotent: each CHECK is dropped and
-- re-added, the seed is NOT EXISTS-guarded, so a re-run lands in the same state
-- and never overwrites an edited row.

BEGIN;

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_customer;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_customer
    CHECK (customer_key IN ('dmart', 'delmonte', 'apollo'));

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_format;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_format
    CHECK (label_format IN ('dmart_brand', 'imported', 'delmonte', 'apollo'));

INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g,
        packets_per_carton, mrp, shelf_life_months, updated_by)
SELECT 'apollo', 'Apollo Life Arabian Dates 500g', 'apollo', 'ARABIAN DATES 500g', 500,
       24, NULL, 9, 'migration 151'
 WHERE NOT EXISTS (
     SELECT 1 FROM carton_label_master m
      WHERE m.customer_key = 'apollo'
        AND lower(m.fg_sku_name) = lower('Apollo Life Arabian Dates 500g')
 );

COMMIT;
