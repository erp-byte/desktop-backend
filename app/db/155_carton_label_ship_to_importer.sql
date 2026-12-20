-- 155_carton_label_ship_to_importer.sql — the last two labels of Downloads\Labels.
--
-- WHAT: two more layouts in carton_label_master (143, 144, 151, 152), both for
-- the 'candor' rows that print for any customer, and the two labels that use
-- them:
--
--   ship_to        label 002 (F06): a delivery-address label — the person, the
--                  trade name, the phone number, the company and its address.
--                  No product, batch or dates on it. The consignee is the row's
--                  "marketed by" name and address, the phone its article_no,
--                  the trade name its packer_caption.
--   importer_text  label 081 (F09): the all-text label of imported goods sold
--                  on in their import carton — name, ingredients, allergen /
--                  food category lines (storage_text), net weight, batch,
--                  production and expiry month, the producer ("marketed by"
--                  name), origin, the importer block and its FSSAI licence.
--
-- SEED: label 081 under the ERP's "Pecan Nuts" (10 kg, 18 months: April 2026 ->
-- October 2027 on the label). Label 002 names no product — its file is called
-- "ALMOND BULK 30 KG" and the ERP has no such article — so it is seeded under
-- that name and prints once the row's article is changed, on Production ->
-- Carton Labels, to the article that ships to this address.
--
-- Also brings DMart's Roasted Pumpkin Seeds 200 g row up to its current label
-- (see the UPDATE at the end).
--
-- DEPLOY: after 152, before or with the backend that knows these layouts.
-- Idempotent: the CHECK is dropped and re-added, both rows NOT EXISTS-guarded.

BEGIN;

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_format;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_format
    CHECK (label_format IN ('dmart_brand', 'imported', 'delmonte', 'apollo',
                            'trent_mrp', 'trent_loose', 'copack', 'candor_own', 'bulk',
                            'compact', 'more_munchin', 'hoh_loose',
                            'delmonte_wholesale', 'eatrite', 'noice',
                            'importer_text', 'ship_to'));

INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        shelf_life_months, article_no, ingredients, packer_caption, storage_text, country_of_origin,
        marketer_name, marketer_address, importer_name, importer_address, importer_fssai, updated_by)
SELECT 'candor', v.fg, v.format, v.name, v.pack, 1, v.months, v.article, v.ingredients, v.caption,
       v.storage, v.origin, v.mname, v.maddr, v.iname, v.iaddr, v.ifssai, 'migration 155'
  FROM (VALUES
      ('Pecan Nuts', 'importer_text', 'HABIT PECAN MAMMOTH HALVES DR', 10000::numeric, 18,
       NULL::text, 'PECAN', NULL::text,
       E'ALLERGEN: CONTAINS NUTS (PECAN)\nPROPRIETARY FOOD: 4.1.2.2 DRIED FRUITS, NUTS AND SEEDS', 'USA',
       'CHASE PECAN LP, TEXAS 76877.', NULL::text, 'FRUNUTS EXIM LLP',
       E'F59 APMC MARKET NO.1, PHASE II, SECTOR 19, VASHI INDIA.\nCONTACT CUSTOMER CARE EXECUTIVE ON:\n+91 9930332333 OR EMAIL: atc@theatco.com\nor above mentioned address in case of complaints or feedback',
       '10018022007196'),
      ('Almond Bulk 30 Kg', 'ship_to', 'JINAL VIKAMSEY', 30000, 12,
       '+919833414990', NULL, 'Bigbasket.com', NULL, NULL,
       'SUPERMARKET GROCERY SUPPLIES PVT LTD',
       E'8TH FLOOR FAIRWAY BUSINESS\nPARK EMBASSY GOLF LINKS\nBUSINESS PARK CHALLAGHATTA\nBENGALURU,KARNATAKA 560071',
       NULL, NULL, NULL)
  ) AS v(fg, format, name, pack, months, article, ingredients, caption, storage, origin,
         mname, maddr, iname, iaddr, ifssai)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = 'candor' AND lower(m.fg_sku_name) = lower(v.fg));

-- Label 013 (D MART PUMPKIN 200g, 19 Dec 2026) prints "HEALTHY CHOICE ROASTED
-- PUMPKIN SEEDS - 200 g" at MRP 290; migration 143 seeded the April file's name
-- and MRP 205. Brought up to the current label only while the row is still
-- exactly as 143 left it — a row someone has edited is theirs.
UPDATE carton_label_master
   SET name_on_label = 'HEALTHY CHOICE ROASTED PUMPKIN SEEDS - 200 g',
       mrp = 290.00, updated_by = 'migration 155', updated_at = now()
 WHERE customer_key = 'dmart'
   AND lower(fg_sku_name) = lower('Healthy Choice Roasted Pumpkin Seeds 200 g')
   AND updated_by = 'migration 143'
   AND mrp = 205.00
   AND name_on_label = 'HEALTHY CHOICE PUMPKIN SEEDS - 200 g';

COMMIT;
