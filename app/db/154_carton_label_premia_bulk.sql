-- 154_carton_label_premia_bulk.sql — the six labels of Downloads\Labels that
-- migration 152 left for the screen, now set up.
--
-- WHAT: six more rows in carton_label_master, each under the article's name in
-- the ERP. No schema change: the layouts ('compact', 'bulk') and customers are
-- 152's.
--
--   dmart   compact  the four-line 4 x 2 in sticker (F03) of DMart's Premia
--                    nuts — labels 008, 029, 030, 033: black pepper cashew,
--                    salted almond, salted cashew, smoked almond, 100 g x 24,
--                    six months. All four are on Avenue Supermarts job cards.
--   candor  compact  label 034 "SNACKS MIX MASALA 100g" x 24 — the ERP's
--                    "Royal Traditon Snack Masala Mix 100g"; no customer of its
--                    own, so it prints for whoever the card is for.
--   candor  bulk     label 024 "APRICOTS NUTS KERNEL", 50 kg — the ERP's
--                    "Apricot Kernel". The label file prints month-year dates
--                    (DEC 2026 / DEC 2028); the sticker prints dd/mm/yyyy.
--
-- Names, packets and shelf life are as the label files print them. Edit any of
-- it on Production -> Carton Labels, not here.
--
-- DEPLOY: after 152 (its CHECKs name 'compact', 'bulk' and 'candor').
-- Idempotent: every row is NOT EXISTS-guarded, so a re-run changes nothing and
-- never overwrites an edited row.

BEGIN;

INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        shelf_life_months, packer_name, packer_address, packer_fssai, updated_by)
SELECT v.customer, v.fg, v.format, v.name, v.pack, v.packets, v.months, v.pname, v.paddr, v.pfssai,
       'migration 154'
  FROM (VALUES
      ('dmart',  'Premia Cashew Black Pepper 100 Gm',    'compact', 'BLACK PEPPER CASHEW 100g', 100::numeric, 24, 6, NULL::text, NULL::text, NULL::text),
      ('dmart',  'Premia Almond Salted 100 Gm',          'compact', 'SALTED ALMOND 100 g',      100,          24, 6, NULL, NULL, NULL),
      ('dmart',  'Premia Cashew Salted 100 Gm',          'compact', 'SALTED CASHEW 100 g',      100,          24, 6, NULL, NULL, NULL),
      ('dmart',  'Premia Almonds Smokd-100g',            'compact', 'SMOKED ALMOND 100 g',      100,          24, 6, NULL, NULL, NULL),
      ('candor', 'Royal Traditon Snack Masala Mix 100g', 'compact', 'SNACKS MIX MASALA 100g',   100,          24, 6, NULL, NULL, NULL),
      ('candor', 'Apricot Kernel',                       'bulk',    'APRICOTS NUTS KERNEL',     50000,         1, 24, 'Candor Foods Pvt.Ltd.',
       E'Plot No.A-185, TTC Industrial Area,MIDC,Kairne,Navi-Mumbai 400709 Maharashtra,India\nwww.candorfoods.in', '11521998000014')
  ) AS v(customer, fg, format, name, pack, packets, months, pname, paddr, pfssai)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = v.customer AND lower(m.fg_sku_name) = lower(v.fg));

COMMIT;
