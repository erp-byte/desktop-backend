-- 152_carton_label_more_formats.sql — the rest of Candor's carton labels in the
-- carton label master.
--
-- WHAT: lets carton_label_master (migrations 143, 144, 151) hold the labels of
-- Downloads\Labels (20 Dec 2026: 106 BarTender files and 3 PDFs, 13 formats).
-- DMart's sticker, the imported-fruit label and Apollo's were already here; this
-- adds the other layouts, the customers they belong to, and the articles.
--
--   customer   job card customer                    layouts
--   trent      Trent Hypermarket                    trent_mrp (F08), trent_loose (F07)
--   copack     Natch / Alpino / Bajo                copack (F02b)
--   more       More Retail (ABRL)                   more_munchin (F04), compact (F03)
--   handful    Handful of Health                    hoh_loose (F10)
--   medplus    MedPlus Health Services              eatrite (F12)
--   scootsy    Scootsy Logistics (Noice)            noice (F13)
--   delmonte   Del Monte Foods (already here)       + delmonte_wholesale (F11)
--   dmart      Avenue Supermarts (already here)     + compact (F03)
--   candor     any customer (own label / bulk)      candor_own (F02c), bulk (F05), compact (F03)
--
-- 'candor' is not a customer on job cards: a card whose customer has no row for
-- its article falls back to the article's 'candor' row, so own-label and bulk
-- cartons print whoever they are sold to.
--
-- NEW COLUMNS: article_no (the customer's article number — Trent prints it; on
-- Handful of Health's label it is the Code 128 item code), ingredients (the
-- loose labels of roasted / sweetened articles), packer_caption (the words in
-- front of the packing unit: "PROCESSED & PACKED BY", "Manufactured By", …).
--
-- SEED: 63 rows, each under the article's name in the ERP (all_sku / SO lines),
-- with what the label file prints: name, pack, packets, MRP, shelf life, EAN,
-- article number and the party blocks. MRP is per packet (the Trent label prints
-- MRP x packets). Text is copied as printed. Edit any of it on Production ->
-- Carton Labels, not here.
--
-- DEPLOY: before or with the backend that knows these layouts (until then a save
-- in one of them answers 503 naming this file). Idempotent: ADD COLUMN IF NOT
-- EXISTS, each CHECK dropped and re-added, every seed row NOT EXISTS-guarded, so
-- a re-run lands in the same state and never overwrites an edited row.

BEGIN;

ALTER TABLE carton_label_master
    ADD COLUMN IF NOT EXISTS article_no      TEXT,
    ADD COLUMN IF NOT EXISTS ingredients     TEXT,
    ADD COLUMN IF NOT EXISTS packer_caption  TEXT;

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_customer;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_customer
    CHECK (customer_key IN ('dmart', 'delmonte', 'apollo', 'trent', 'copack', 'more',
                            'handful', 'medplus', 'scootsy', 'candor'));

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_format;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_format
    CHECK (label_format IN ('dmart_brand', 'imported', 'delmonte', 'apollo',
                            'trent_mrp', 'trent_loose', 'copack', 'candor_own', 'bulk',
                            'compact', 'more_munchin', 'hoh_loose',
                            'delmonte_wholesale', 'eatrite', 'noice'));

-- ── Trent: MRP carton label (F08) ────────────────────────────────────────────
INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        mrp, shelf_life_months, article_no, ean_code, packer_caption, packer_name, packer_address,
        packer_fssai, marketer_name, marketer_address, marketer_fssai, storage_text, updated_by)
SELECT 'trent', v.fg, 'trent_mrp', v.name, v.pack, v.packets, v.mrp, v.months, v.article, v.ean,
       'PROCESSED & PACKED BY', 'Candor Foods Private Limited',
       E'W-202A MIDC, TTC Industrial Area, Khairne, Navi Mumbai, Navi Mumbai Municipal Corporation Vibhag A,\nThane, Maharashtra - 400710.',
       '10016022005363', 'Trent Hypermarket Pvt. Ltd.',
       E'26th Floor,Vios Tower, New Cuffe Parade, Sewri – Chembur Road, Near\nImax Dome Theatre, Wadala, Mumbai, Maharashtra – 400 037.',
       '10017022006910', 'STORE IN A COOL & DRY PLACE. ONCE OPENED, STORE IN AN AIRTIGHT CONTAINER.',
       'migration 152'
  FROM (VALUES
      ('Fabsta Almond Roasted 200g (1468499)',      'ALMOND ROASTED',              200::numeric,  36,  350.00::numeric, 4, '1468499', '2050007726821'),
      ('FABSTA ALMOND RSTD SAL 100G',               'Almond Roasted Salted 100 g', 100,          150,  155.00,          4, '1455546', '2050007700005'),
      ('FABSTA ALMOND RSTD SAL 200G',               'Almond Roasted Salted 200 g', 200,           36,  265.00,          4, '1412110', '2050007459316'),
      ('Fabsta Cashew W320 Roasted 200g (1468502)', 'CASHEW W320 ROASTED',         200,           36,  350.00,          4, '1468502', '2050007726852'),
      ('FABSTA CASHEW RS W320 100G',                'Cashew Roasted Salted 100 g', 100,          150,  165.00,          4, '1455544', '2050007699989'),
      ('FABSTA CASHEW RS W320 200G',                'Cashew Roasted Salted 200 g', 200,           36,  390.00,          4, '1412110', '2050007459323'),
      ('Fabsta Almond Regular 500g',                'ALMONDS REGULAR',             500,           35,  700.00,          6, '1356154', '2050007324935'),
      ('Fabsta Almond Regular 100g',                'ALMOND REGULAR',              100,          100,  160.00,          6, '1372119', '2050007354123'),
      ('Fabsta Almond Regular 200g',                'ALMONDS REGULAR',             200,           60,  300.00,          6, '1340424', '2050007271079'),
      ('Fabsta Almond 100g',                        'ALMONDS',                     100,          100,  150.00,          6, '1453435', '2050007695011'),
      ('Fabsta Almond 200g',                        'ALMONDS',                     200,           60,  290.00,          6, '1453436', '2050007695028'),
      ('Fabsta Almond 500g',                        'ALMONDS',                     500,           35,  650.00,          6, '1406597', '2050007324935'),
      ('Fabsta Black Raisins 200g',                 'BLACK RAISINS SEEDED',        200,           36,  115.00,          4, '1349470', '2050007318842'),
      ('Fabsta Rstd Flax Seeds 100g',               'ROASTED FLAX SEEDS',          100,           30,   55.00,          6, '1461471', '2050007710783'),
      ('Fabsta Rstd Pumpkin Seeds 100g',            'ROASTED PUMPKIN SEEDS',       100,           30,  100.00,          6, '1461473', '2050007710806'),
      ('Fabsta Rstd Sunflower Seeds 100g',          'ROASTED SUNFLOWER SEEDS',     100,           30,   70.00,          6, '1461474', '2050007711216'),
      ('Fabsta Rstd Melon Seeds 100g',              'ROASTED WATERMELON SEEDS',    100,           30,  190.00,          6, '1461472', '2050007710790'),
      ('Fabsta Walnut Split 100gm',                 'WALNUT SPLIT',                100,           80,  300.00,          4, '1455617', '2050007700616'),
      ('Fabsta Walnut Split 250g',                  'WALNUT SPLIT',                250,           40,  700.00,          4, '1345259', '2050007307525'),
      ('Fabsta Walnut Split 500g',                  'WALNUT SPLIT',                500,           20, 1400.00,          4, '1365097', '2050007337546')
  ) AS v(fg, name, pack, packets, mrp, months, article, ean)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = 'trent' AND lower(m.fg_sku_name) = lower(v.fg));

-- ── Trent: loose label (F07) — the carton label; one packet prints the unit one ─
INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        shelf_life_months, article_no, ean_code, country_of_origin, ingredients, packer_caption,
        packer_name, packer_address, packer_fssai, storage_text, updated_by)
SELECT 'trent', v.fg, 'trent_loose', v.name, v.pack, v.packets, v.months, v.article, v.ean,
       v.origin, v.ingredients, v.caption, 'Candor Foods Private Limited',
       'W-202A MIDC, TTC Industrial Area, Khairne, Navi Mumbai,Thane, Maharashtra, India - 400710.',
       '10016022005363', 'STORE IN A COOL & DRY PLACE.', 'migration 152'
  FROM (VALUES
      ('Ez Kishmish Afghani Loose',                    'Ez Kishmish Afghani Loose',            1000::numeric, 10, 6, '1459053', '2050007707356', 'AFGHANISTAN', NULL::text, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Pista Roasted Salted Akbari Loose',         'Ex Pista Roasted Salted Akbari Loose', 1000, 10, 6, '1459065', '2050007707479', 'INDIA', 'Inshell Pistachio (98.0%) & Iodized Salt (2%)', 'PROCESSED, PACKED& MARKETED BY'),
      ('Ez Almond California Bold Loose',              'Ex Almond California Bold Loose',      1000,  5, 6, '1459017', '2050007706694', 'USA', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Almond California Regular Loose',           'Ex Almond California Regular Loose',   1000, 10, 6, '1459018', '2050007706700', 'USA', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Almond Mamra Regular Loose (1459019)',      'Ez Almond Mamra Regular Loose',        1000,  5, 6, '1459019', '2050007707011', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Almond Mammra Regular Loose',               'Ez Almond Mamra Regular Loose',        1000,  5, 6, '1459019', '2050007707011', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Almond Rstd Salted Loose',                  'Ez Almond Rstd Salted Loose',          1000,  5, 6, '1459020', '2050007707028', 'INDIA', 'Almond Kernels (98.5%) & Iodized Salt (1.5%)', 'PROCESSED, PACKED& MARKETED BY'),
      ('Ez Anjeer Small Loose',                        'Ex Anjeer Small Loose',                1000, 10, 6, '1459024', '2050007707066', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Black Raisin Loose (1459026)',              'Ez Black Raisin Loose',                1000, 10, 6, '1459026', '2050007707080', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Black Raisin Seedless Loose',               'Ez Black Raisin Seedless Loose',       1000,  5, 6, '1459027', '2050007707097', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Blue Berry Loose',                          'Ex Blueberry Loose',                   1000,  5, 6, '1459028', '2050007707103', 'USA', 'Blueberries (60%), Sugar(38%),Sunflower Oil.', 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Cashew 210 Loose',                          'Ez Cashew 210 Loose',                  1000,  9, 6, '1459030', '2050007707127', 'INDIA', NULL, 'PACKED& MARKETED BY'),
      ('Ez Cashew 240 Loose',                          'Ez Cashew 240 Loose',                  1000, 10, 6, '1459031', '2050007707134', 'INDIA', NULL, 'PACKED& MARKETED BY'),
      ('Ez Cashew 320 Loose',                          'Ez Cashew 320 Loose',                  1000, 10, 6, '1459032', '2050007707141', 'INDIA', NULL, 'PACKED& MARKETED BY'),
      ('Ez Cashew 4pc Loose',                          'Ex Cashew 4pc Loose',                  1000, 10, 6, '1459033', '2050007707158', 'INDIA', NULL, 'PACKED& MARKETED BY'),
      ('Ez Cashew Roasted Salted Loose',               'Ez Cashew Rstd Salted Loose',          1000,  5, 6, '1459035', '2189040000008', 'INDIA', 'Cashew Kernels (98.5%) & Iodized Salt (1.5%)', 'PROCESSED, PACKED& MARKETED BY'),
      ('Ez Chilean Walnut Giri Regular Loose',         'Ex Chilean Walnut Giri Regular Loose',  500, 20, 6, '1459037', '2050007707196', 'CHILE', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Chilean Walnut Giri Small Loose (1459038)', 'Ez Chilean Walnut Giri Small Loose',    500, 20, 4, '1459038', '2050007707202', 'CHILE', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Cranberry Loose',                           'Ex Cranberry Loose',                   1000,  5, 6, '1459041', '2050007707233', 'USA', 'Cranberries (60%), Sugar(38%),Sunflower Oil.', 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Dried Apricot Loose',                       'Ex Dried Apricot Loose',               1000,  5, 6, '1459044', '2050007707264', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Green Pista Loose (1459047)',               'Ex Green Pista Loose',                 1000,  5, 6, '1459047', '2050007707295', 'INDIA', 'Inshell Pistachio (98.0%) & Iodized Salt (2%)', 'PROCESSED, PACKED& MARKETED BY'),
      ('Ez Honey Amla Loose (1459048)',                'Ez Honey Amla Loose',                  1000, 10, 4, '1459048', '2050007707301', 'INDIA', 'Dried Indian Gooseberry, Sugar.', 'PACKED& MARKETED BY'),
      ('Ez Khurmani Wet Apricot Loose (1459052)',      'Ez Khurmani Wet Apricot Loose',        1000, 10, 6, '1459052', '2050007707349', 'TURKEY', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Munakka Loose',                             'Ex Munakka Loose',                     1000,  5, 6, '1459063', '2050007707455', 'AFGHANISTAN', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Pista Roasted Salted Irani Loose',          'Ez Pista Roasted Salted Irani Loose',  1000,  5, 6, '1459066', '2050007707486', 'INDIA', 'Inshell Pistachio (98.0%) & Iodized Salt (2%)', 'PROCESSED, PACKED& MARKETED BY'),
      ('Ez Walnut Broken Loose',                       'Ex Walnut Broken Loose',                500, 20, 6, '1459074', '2050007707561', 'CHILE', NULL, 'IMPORTED, PACKED& MARKETED BY'),
      ('Ez Walnut Whole Loose',                        'Ex Walnut Whole Loose',                 500, 10, 6, '1459075', '2050007707578', 'CHILE', NULL, 'IMPORTED, PACKED& MARKETED BY')
  ) AS v(fg, name, pack, packets, months, article, ean, origin, ingredients, caption)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = 'trent' AND lower(m.fg_sku_name) = lower(v.fg));

-- ── Co-packed brands: Candor carton label, marketed-by variant (F02b) ────────
INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        shelf_life_months, ean_code, country_of_origin, packer_caption, packer_name, packer_address,
        packer_fssai, marketer_name, marketer_address, marketer_fssai, storage_text, updated_by)
SELECT 'copack', v.fg, 'copack', v.name, v.pack, v.packets, v.months, v.ean, 'INDIA', v.caption,
       'Candor Foods Pvt. Ltd,', v.paddr, v.pfssai, v.mname, v.maddr, v.mfssai,
       'STORE IN A COOL, DRY & HYGIENIC PLACE.', 'migration 152'
  FROM (VALUES
      ('Chipotle Honey Coated Peanuts 200g', 'HONEY CHIPOTLE COATED PEANUT 200g', 200::numeric, 24, 12, '8906127551277', 'Packed By',
       E'PLOT NO. W202(A), TTC Industrial Area,\nkhairane, MIDC ,OF THANE BELAPUR ROAD\nNavi Mumbai, Thane, Maharashtra - 400709.', '10016022005363',
       'ALPINO HEALTH FOODS PVT LTD.', E'Bungalow no.7 nepolean Estate, Near VR mall\nDumas Roas, Magdalla, Surat 395007 GJ', '10716022000249'),
      ('Smokey BBQ Coated Peanuts 200g', 'SMOKEY BARBEQUE COATED PEANUT 200g', 200, 24, 12, '8906127551284', 'Packed By',
       E'PLOT NO. W202(A), TTC Industrial Area,\nkhairane, MIDC ,OF THANE BELAPUR ROAD\nNavi Mumbai, Thane, Maharashtra - 400709.', '10016022005363',
       'ALPINO HEALTH FOODS PVT LTD.', E'Bungalow no.7 nepolean Estate, Near VR mall\nDumas Roas, Magdalla, Surat 395007 GJ', '10716022000249'),
      ('Alpino Peanut Crackers Smokey BBQ 60g', 'SMOKEY BBQ COATED PEANUT 60g', 60, 72, 12, '8906127551390', 'Packed By',
       E'PLOT NO. W202(A), TTC Industrial Area,\nkhairane, MIDC ,OF THANE BELAPUR ROAD\nNavi Mumbai, Thane, Maharashtra - 400709.', '10016022005363',
       'ALPINO HEALTH FOODS PVT LTD.', E'Bungalow no.7 nepolean Estate, Near VR mall\nDumas Roas, Magdalla, Surat 395007 GJ', '10716022000249'),
      ('Alpino Peanut Crackers Chipotle Honey 60g', 'HONEY CHIPOTLE COATED PEANUT 60g', 60, 72, 12, '8906127551383', 'Packed By',
       E'PLOT NO. W202(A), TTC Industrial Area,\nkhairane, MIDC ,OF THANE BELAPUR ROAD\nNavi Mumbai, Thane, Maharashtra - 400709.', '10016022005363',
       'ALPINO HEALTH FOODS PVT LTD.', E'Bungalow no.7 nepolean Estate, Near VR mall\nDumas Roas, Magdalla, Surat 395007 GJ', '10716022000249'),
      ('Protein Chef Roasted Peanut Pudina 90g', 'PUDINA ROASTED PEANUTS', 90, 50, 6, '8906112996304', 'Manufactured By',
       E'PLOT NO. A185, TTC Industrial Area,\nkhairane, MIDC ,OF THANE BELAPUR ROAD\nNavi Mumbai, Thane, Maharashtra - 400709.', '11521998000014',
       'BAJO FOODS PRIVATE LIMITED', E'SY NO.32/1, COMMERCIAL COMPLEX , NAGANATHAPURA,\nBARETENA AGRAHARA,ELECTRINIC CITY-\nBANGALORE, INDIA, BANGALORE SOUTH,\nBANGALORE URBAN, KARNATAKA, 560102', '11222999000278'),
      ('Natch Glazed Nut Mix Chilli 120gm', 'MAPLE CHILLI GLAZED NUT MIX', 120, 100, 6, '8906183921236', 'Packed By',
       E'A185, MIDC, TTC Industrial Area, Khairne,\nNavi Mumbai, Thane, Maharashtra - 400709.', '11521998000014',
       'Natch Products & Services Pvt. Ltd,', E'Bldg.B1 gala 1-4,tm Industrial park , pimplas,\nBhiwandi, Thane , Maharashtra 421302,India', '10017022006956'),
      ('Natch Glazed Nut Mix Chilli 120g', 'MAPLE CHILLI GLAZED NUT MIX', 120, 100, 6, '8906183921236', 'Packed By',
       E'A185, MIDC, TTC Industrial Area, Khairne,\nNavi Mumbai, Thane, Maharashtra - 400709.', '11521998000014',
       'Natch Products & Services Pvt. Ltd,', E'Bldg.B1 gala 1-4,tm Industrial park , pimplas,\nBhiwandi, Thane , Maharashtra 421302,India', '10017022006956'),
      ('Natch Glazed Nut Mix Cinnamon 120gm', 'MAPLE CINNAMON GLAZED NUT MIX', 120, 50, 6, '8906183921243', 'Processed & Packed By',
       E'A185, MIDC, TTC Industrial Area, Khairne,\nNavi Mumbai, Thane, Maharashtra - 400709.', '11521998000014',
       'Natch Products & Services Pvt. Ltd,', E'Bldg.B1 gala 1-4,tm Industrial park , pimplas,\nBhiwandi, Thane , Maharashtra 421302,India', '10017022006956'),
      ('Natch Glazed Nut Mix Cinnamon 120g', 'MAPLE CINNAMON GLAZED NUT MIX', 120, 50, 6, '8906183921243', 'Processed & Packed By',
       E'A185, MIDC, TTC Industrial Area, Khairne,\nNavi Mumbai, Thane, Maharashtra - 400709.', '11521998000014',
       'Natch Products & Services Pvt. Ltd,', E'Bldg.B1 gala 1-4,tm Industrial park , pimplas,\nBhiwandi, Thane , Maharashtra 421302,India', '10017022006956')
  ) AS v(fg, name, pack, packets, months, ean, caption, paddr, pfssai, mname, maddr, mfssai)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = 'copack' AND lower(m.fg_sku_name) = lower(v.fg));

-- ── One article each: More, Handful of Health, MedPlus, Scootsy, Del Monte,
--    Candor's own label, and the DMart sticker the label files add ───────────
INSERT INTO carton_label_master
       (customer_key, fg_sku_name, label_format, name_on_label, pack_size_g, packets_per_carton,
        mrp, shelf_life_months, article_no, country_of_origin, packer_caption, packer_name,
        packer_address, packer_fssai, marketer_name, marketer_address, marketer_fssai,
        storage_text, updated_by)
SELECT v.customer, v.fg, v.format, v.name, v.pack, v.packets, v.mrp, v.months, v.article, v.origin,
       v.caption, v.pname, v.paddr, v.pfssai, v.mname, v.maddr, v.mfssai, v.storage, 'migration 152'
  FROM (VALUES
      ('more', 'More Munch In Roasted Salted Almond 190gm', 'more_munchin', 'MORE MUNCHIN R & S ALMOND 190 g',
       190::numeric, 30, NULL::numeric, 6, NULL::text, NULL::text, 'PACKED & MANUFACTURED BY', 'CANDOR FOODS PVT. LTD.',
       E'Plot No.A-185, TTC Industrial Area,MIDC,Kairne,Navi-Mumbai\n400709 Maharashtra,India   www.candorfoods.in', '11521998000014',
       NULL::text, NULL::text, NULL::text, NULL::text),
      ('handful', 'Dates Maryam Loose', 'hoh_loose', 'Dates Maryam Loose',
       1000, 1, NULL, 6, 'Y0257', NULL, 'PACKED BY', 'Candor Foods Private Limited',
       E'W-202A MIDC, TTC\nIndustrial Area, Khairne, Navi Mumbai,Thane, Maharashtra, India - 400710.', '10016022005363',
       'Handful of Health pvt.ltd.', E'Plot No.A-101,TTC Industrial Area,MIDC,kairne,Navi-Mumbai\n400710 Maharashtra,India\nwww.handfulofhealth', '11522998000380', NULL),
      ('medplus', 'GI- Eatrite Fard Dates 500gm', 'eatrite', 'EATRITE Fard Dates',
       500, 16, NULL, 6, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
      ('scootsy', 'NOICE Date Bites (18g*5)', 'noice', 'DRYFRUIT DATE BITE 90g',
       90, 40, NULL, 4, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
      ('delmonte', 'Delmonte Royal Fard Dates 200gm [1 Case x 36 Unit] Promo', 'delmonte_wholesale', 'Royal Arabian Fard Dates (PROMO)',
       200, 36, NULL, 12, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
      ('candor', 'California Pista Inshell Roasted and Salted', 'candor_own', 'ROASTED AND SALTED CALIFORNIA PISTA',
       10000, 1, NULL, 6, NULL, 'INDIA', 'Process Packed & Marketed By', 'Candor Foods Pvt. Ltd,',
       E'PLOT NO,W202(A) MIDC, TTC Industrial Area, Khairne,\nNavi Mumbai, Thane, Maharashtra - 400710.', '10016022005363',
       NULL, NULL, NULL, 'STORE IN A COOL, DRY & HYGIENIC PLACE.'),
      ('dmart', 'Healthy Choice Chia Seeds 100 g', 'dmart_brand', 'HEALTHY CHOICE CHIA SEEDS - 100 g',
       100, 50, 80.00, 9, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
  ) AS v(customer, fg, format, name, pack, packets, mrp, months, article, origin, caption, pname,
         paddr, pfssai, mname, maddr, mfssai, storage)
 WHERE NOT EXISTS (SELECT 1 FROM carton_label_master m
                    WHERE m.customer_key = v.customer AND lower(m.fg_sku_name) = lower(v.fg));

COMMIT;
