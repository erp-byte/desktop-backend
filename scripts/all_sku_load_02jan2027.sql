-- all_sku: add / update the 92 articles in backend/"all_sku (1).xlsx" (2 Jan 2027).
-- Built by backend/scratch/all_sku_load_02jan2027.py; rebuild it if the workbook changes.
--
-- For each article in the file, matched on its name (case and spaces ignored):
--   * already in all_sku (under any sku_id): its type, group, sub-group, uom,
--     sale group and GST are set to the file's. A blank in the file keeps what
--     is there. Its sku_id is not changed.
--   * not in all_sku: it is added under the file's sku_id.
--   * not in all_sku, but the file's sku_id belongs to another article: it is
--     NOT added, and the second check below lists it.
-- Nothing is deleted. Running it a second time changes nothing.
--
-- Columns: the file's "created_at" column holds the sale group (Bulk/VA/RPC/PM)
-- and goes to sale_group; its "sale_group" column holds the customer / brand,
-- which all_sku has no column for, so it is not loaded. created_at,
-- batch_strategy, min_shelf_life_days and sfg_code keep their defaults.
--
-- Left blank because the file has nothing usable:
--   row 2 94376862 Al Barakah Premium Omani Dates 400g: no sale group - left blank
--   row 3 94376863 Al Barakah Safavi Regular Wet Dates: no sale group ('bulk' is in the customer column) - left blank
--   row 19 94376885 GI-EATRITE NUTS SALTED CASHEW 30 GMS: no sale group - left blank
--   row 53 94376926 Peanut Isolate 80: no sale group - left blank
--   row 56 94376929 PM24-EATRITE Un printed 3 Ply Shipper Carton (370 x 320 x 303mm ): no sale group - left blank
--   row 59 94376932 PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Masala Cashew 30 gms (Nos): no sale group - left blank
--   row 79 94376952 RM0248-Masala Seasoning: no sale group - left blank
--   row 81 94376954 Shishi Dates: no sale group - left blank
--   row 83 94376956 TANDOORI TIKKA TRAIL MIX: uom 0 on a fg - left blank
--
-- Run it in one go: a DB client (the whole file), or on the server
--   venv/bin/python scripts/apply_cold_storage_report.py scripts/all_sku_load_02jan2027.sql --dry-run
-- and then without --dry-run.

BEGIN;

DROP TABLE IF EXISTS pg_temp.sku_in;
CREATE TEMP TABLE sku_in (
    xl_row      int     NOT NULL,
    sku_id      bigint  NOT NULL,
    particulars text    NOT NULL,
    item_type   text    NOT NULL,
    item_group  text,
    sub_group   text,
    uom         numeric,
    sale_group  text,
    gst         numeric,
    name_key    text
) ON COMMIT DROP;

INSERT INTO sku_in (xl_row, sku_id, particulars, item_type, item_group, sub_group, uom, sale_group, gst) VALUES
(2, 94376862, 'Al Barakah Premium Omani Dates 400g', 'fg', 'dates', 'omani', 0.400, NULL, 0.050),
(3, 94376863, 'Al Barakah Safavi Regular Wet Dates', 'rm', 'dates', 'safavi', 1.000, NULL, 0.050),
(4, 94376864, 'ALMOND FLAKES', 'fg', 'almond', 'flakes', 1.000, 'bulk', 0.050),
(5, 94376865, 'Blueberry Coated Dark Chocolate Loose', 'fg', 'blueberry', 'blueberry - coated', 1.000, 'va', 0.050),
(6, 94376866, 'Blueberry Coated Milk Chocolate Loose', 'fg', 'blueberry', 'blueberry - coated', 1.000, 'va', 0.050),
(7, 94376869, 'Carnival Himalayan Salt & Pepper Pistachios 150gm', 'fg', 'pista', 'salt & pepper', 0.150, 'va', 0.050),
(8, 94376870, 'Carnival Pecan Christmas 150g - Gift Box', 'fg', 'premium nuts', 'pecan nuts', 0.150, 'va', 0.050),
(9, 94376871, 'Chocolate Orange Dome Bite 18 g', 'fg', 'bars & cereals', 'orange', 0.018, 'va', 0.050),
(10, 94376872, 'COATED PEANUT BASE WITHOUT SUGAR', 'fg', 'peanuts', 'peanut - coated', 1.000, 'va', 0.050),
(11, 94376873, 'Cocoa Vanilla Dome Bite 18 g', 'fg', 'bars & cereals', 'vanilla', 0.018, 'va', 0.050),
(12, 94376874, 'Coconut Oil', 'rm', 'oil', 'coconut', 1.000, 'va', 0.050),
(13, 94376876, 'Dilato Royal Makhana Peri Peri(60g)', 'fg', 'makhana', 'flavoured', 0.060, 'va', 0.050),
(14, 94376878, 'Emirates Classic Dates 500gm', 'fg', 'dates', 'classi -dates', 0.500, 'bulk', 0.050),
(15, 94376881, 'GI-EATRITE NUTS MASALA CASHEW 30 GMS', 'fg', 'cashew', 'cashew - kernel', 0.030, 'va', 0.050),
(16, 94376882, 'GI-EATRITE NUTS PEPPER CASHEW 30GMS', 'fg', 'cashew', 'cashew - kernel', 0.030, 'va', 0.050),
(17, 94376883, 'GI-EATRITE NUTS PERI PERI CASHEW 30 GMS', 'fg', 'cashew', 'cashew - kernel', 0.030, 'va', 0.050),
(18, 94376884, 'GI-EATRITE NUTS SALTED ALMONDS 30 GMS', 'fg', 'almond', 'almond - kernels', 0.030, 'va', 0.050),
(19, 94376885, 'GI-EATRITE NUTS SALTED CASHEW 30 GMS', 'fg', 'cashew', 'cashew - kernel', 0.030, NULL, 0.050),
(20, 94376886, 'GOOD LIFE MAGAJ 100G', 'fg', 'seeds', 'watermelon', 0.100, 'va', 0.050),
(21, 94376889, 'Jabri Dates', 'rm', 'dates', 'jabri', 1.000, 'va', 0.050),
(22, 94376890, 'KHAREK DATES', 'rm', 'dates', 'kharik', 1.000, 'va', 0.050),
(23, 94376895, 'Medjoul Dates Jumbo Delight', 'rm', 'dates', 'medjoul jumbo', 1.000, 'va', 0.050),
(24, 94376896, 'Medjoul Dates Super Jumbo Delight', 'rm', 'dates', 'medjoul-super jumbo', 1.000, 'va', 0.050),
(25, 94376898, 'Mixed Red Wet Dates', 'rm', 'dates', 'red sayar', 1.000, 'bulk', 0.050),
(26, 94376899, 'More Munch In Roasted Salted Almond 190gm', 'fg', 'almond', 'almond - kernels', 0.190, 'va', 0.050),
(27, 94376900, 'More Munch In Roasted Salted Almond 23 gm', 'fg', 'almond', 'almond - kernels', 0.023, 'va', 0.050),
(28, 94376901, 'More Munch In Roasted Salted Cashew 190 gm', 'fg', 'cashew', 'cashew - kernel', 0.190, 'va', 0.050),
(29, 94376902, 'More Munch In Roasted Salted Cashew 23 gm', 'fg', 'cashew', 'cashew - kernel', 0.023, 'va', 0.050),
(30, 94376903, 'More Munch In Seed Mix 190 gm', 'fg', 'seeds', 'seed mix', 0.190, 'va', 0.050),
(31, 94376904, 'More Munch In Seed Mix 23 gm', 'fg', 'seeds', 'seed mix', 0.023, 'va', 0.050),
(32, 94376905, 'More Munch In Trail Mix 190 gm', 'fg', 'trail mix', 'trail mix', 0.190, 'va', 0.050),
(33, 94376906, 'More Munch In Trail Mix 23 gm', 'fg', 'trail mix', 'trail mix', 0.023, 'va', 0.050),
(34, 94376907, 'NATRUES ALMOND MAMRA 100 GM ( 1480738 )', 'fg', 'almond', 'almond - kernels', 0.100, 'rpc', 0.050),
(35, 94376908, 'NATURES AKBARI PISTACHIOS 200 GM (1480741)', 'fg', 'pista', 'pista - inshell', 0.200, 'rpc', 0.050),
(36, 94376909, 'NATURES ALMOND MAMARA 250 GM (1480739)', 'fg', 'almond', 'almond - kernels', 0.250, 'rpc', 0.050),
(37, 94376910, 'NATURES ALMOND MAMARA 500 GM (1480740)', 'fg', 'almond', 'almond - kernels', 0.500, 'rpc', 0.050),
(38, 94376911, 'NATURES BLACK CURRENT 250 GM (1480744)', 'fg', 'blackcurrant', 'dried blackcurrant', 0.250, 'rpc', 0.050),
(39, 94376912, 'NATURES PRUNES 275 GM (1480743)', 'fg', 'prunes', 'prunes - pitted', 0.275, 'rpc', 0.050),
(40, 94376913, 'NATURES SINDUKANI RAISIN 250 GM (1480742)', 'fg', 'raisin', 'raisin - indian', 0.250, 'bulk', 0.050),
(41, 94376914, 'NUTWORKS MACADAMIA FINGER LIME & JALAPENO 75G PCH', 'fg', 'premium nuts', 'macadamia nuts', 0.075, 'rpc', 0.050),
(42, 94376915, 'NUTWORKS MACADAMIA ROAST SALT INSHELL 100G PCH', 'fg', 'premium nuts', 'macadamia nuts', 0.100, 'rpc', 0.050),
(43, 94376916, 'NUTWORKS MACADAMIA ROSEMARY & SEASALT 75G PCH', 'fg', 'premium nuts', 'macadamia nuts', 0.075, 'rpc', 0.050),
(44, 94376917, 'NUTWORKS MACADAMIA WASABI 75G PCH', 'fg', 'premium nuts', 'macadamia nuts', 0.075, 'rpc', 0.050),
(45, 94376918, 'Open Secret Masala Coated POP 40 g', 'fg', 'peanuts', 'peanut - coated', 0.040, 'va', 0.050),
(46, 94376919, 'Packing of Goods, Plastics, Closures 3923', 'pm', 'packaging', 'pm', 0.000, 'pm', 0.180),
(47, 94376920, 'Palmi Cranberry Loose', 'fg', 'cranberry', 'cranberry - whole', 1.000, 'bulk', 0.050),
(48, 94376921, 'PARSI DAIRY Himalayan Pink Salt Almonds 100 Grams', 'fg', 'almond', 'almond - kernels', 0.100, 'bulk', 0.050),
(49, 94376922, 'PARSI DAIRY Lime and Chilli Cashews 100 Grams', 'fg', 'cashew', 'cashew - kernel', 0.100, 'bulk', 0.050),
(50, 94376923, 'PARSI DAIRY Peri Peri Almonds 100 Grams', 'fg', 'almond', 'almond - kernels', 0.100, 'bulk', 0.050),
(51, 94376924, 'PARSI DAIRY Salted Cashews 100 Grams', 'fg', 'cashew', 'cashew - kernel', 0.100, 'bulk', 0.050),
(52, 94376925, 'PARSI DAIRY Smoked Almonds 100 Grams', 'fg', 'almond', 'smoked almond', 0.100, 'bulk', 0.050),
(53, 94376926, 'Peanut Isolate 80', 'fg', 'peanuts', 'peanut - coated', 0.080, NULL, 0.050),
(54, 94376927, 'Pecan Trail Mix 100g Pet Jar', 'fg', 'premium nuts', 'pecan nuts', 0.100, 'va', 0.050),
(55, 94376928, 'PM24- Bajo-Lo Crunchy Coated Peanuts 50g Pouch W-110mm*H-160*T-77mm', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(56, 94376929, 'PM24-EATRITE Un printed 3 Ply Shipper Carton (370 x 320 x 303mm )', 'pm', 'packaging', 'carton', 0.000, NULL, 0.050),
(57, 94376930, 'PM24-HOH_Carnival Madhur Mahotsav 400g 5 Ply Carton', 'pm', 'packaging', 'festival box', 0.000, 'pm', 0.050),
(58, 94376931, 'PM24-Medplus Flavoured Nuts _3 Ply Shipper Carton (375 x 325 x 315) Printed', 'pm', 'packaging', 'carton', 0.000, 'pm', 0.050),
(59, 94376932, 'PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Masala Cashew 30 gms (Nos)', 'pm', 'packaging', 'pouch', 0.000, NULL, 0.180),
(60, 94376933, 'PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Pepper Cashew 30 gms (Nos)', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(61, 94376934, 'PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Peri Peri Cashew 30 gms (Nos)', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(62, 94376935, 'PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Salted Almond (Nos)', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(63, 94376936, 'PM24-Medplus MultiColour Digi Prntd Pouch 85x50mm_Salted Cashew 30 gms (Nos)', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(64, 94376937, 'PM24-True Elements - Marico -5 Ply Corrugated Carton with Honeycomb Partition forTin Jar', 'pm', 'packaging', 'carton', 0.000, 'pm', 0.050),
(65, 94376938, 'PM24-True Elements - Marico 5 Ply Corrugated Carton with Partition for Mono carton', 'pm', 'packaging', 'carton', 0.000, 'pm', 0.050),
(66, 94376939, 'PM24-True Elements -Marico Choco Orange Date Bites 20g x 10 u Tin Can with lids', 'pm', 'packaging', 'lid', 0.000, 'pm', 0.180),
(67, 94376940, 'PM24-True Elements -Marico Choco Orange Date Bites 20g, (70x95) Pouch Roll', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(68, 94376941, 'PM24-True Elements -Marico Choco Orange Date Bites 20g, Mono Carton', 'pm', 'packaging', 'monocarton', 0.000, 'pm', 0.050),
(69, 94376942, 'PM24-True Elements -Marico Classic Date Bites 20g x 10 u Tin Can with lids', 'pm', 'packaging', 'lid', 0.000, 'pm', 0.180),
(70, 94376943, 'PM24-True Elements -Marico Classic Date Bites 20g, (70x95) Pouch Roll', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(71, 94376944, 'PM24-True Elements -Marico Classic Date Bites 20g, Mono Carton', 'pm', 'packaging', 'monocarton', 0.000, 'pm', 0.050),
(72, 94376945, 'PM24-True Elements -Marico Rose Date Bites 20g x 10 u Tin Can with lids', 'pm', 'packaging', 'lid', 0.000, 'pm', 0.180),
(73, 94376946, 'PM24-True Elements -Marico Rose Date Bites 20g, (70x95) Pouch Roll', 'pm', 'packaging', 'pouch', 0.000, 'pm', 0.180),
(74, 94376947, 'PM24-True Elements -Marico Rose Date Bites 20g, Mono Carton', 'pm', 'packaging', 'monocarton', 0.000, 'pm', 0.050),
(75, 94376948, 'PM24_HOH_Carnival Magic Moment 600g 5 Ply Carton', 'pm', 'packaging', 'carton', 0.000, 'pm', 0.050),
(76, 94376949, 'PM24_HOH_Carnival Shubhkamnaiye 300g 5 Ply Carton', 'pm', 'packaging', 'carton', 0.000, 'pm', 0.050),
(77, 94376950, 'Protein Chef Masala Baked Coated Peanuts 50g', 'fg', 'peanuts', 'peanut - coated', 0.050, 'va', 0.050),
(78, 94376951, 'Protein Chef Masala Baked Coated Peanuts 60g', 'fg', 'peanuts', 'peanut - coated', 0.060, 'va', 0.050),
(79, 94376952, 'RM0248-Masala Seasoning', 'rm', 'seasoning', 'masala seasoning', 1.000, NULL, 0.050),
(80, 94376953, 'Royal Delight Stuffed Medjul Large Dates 6 pcs', 'fg', 'dates', 'medjoul-general', 0.144, 'rpc', 0.050),
(81, 94376954, 'Shishi Dates', 'rm', 'dates', 'shishi', 1.000, NULL, 0.050),
(82, 94376955, 'Stuff Medjoul Dates 25 Pc', 'fg', 'dates', 'medjoul-general', 0.600, 'va', 0.050),
(83, 94376956, 'TANDOORI TIKKA TRAIL MIX', 'fg', 'trail mix', 'trail mix', NULL, 'rpc', 0.050),
(84, 94376957, 'True Elements Choco Orange Date Bite (Tin) 20 g x 10', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(85, 94376958, 'True Elements Choco Orange Date Bite 20 g', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(86, 94376959, 'True Elements Classic Date Bite (Tin) 20 g x 10', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(87, 94376960, 'True Elements Classic Date Bite 20 g', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(88, 94376961, 'True Elements Rose Date Bite (Tin) 20 g x 10 units', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(89, 94376962, 'True Elements Rose Date Bite 20 g', 'fg', 'bars & cereals', 'bites', 0.020, 'va', 0.050),
(90, 94376963, 'Vedaka Chia Seeds 1kg ( B0D9P16WZQ ) New', 'fg', 'seeds', 'chia', 1.000, 'bulk', 0.050),
(91, 94376964, 'Vedaka Pine Nuts Unshelled (Chilgoza) 100g', 'fg', 'premium nuts', 'pine nuts', 0.100, 'va', 0.050),
(92, 94376965, 'Vedaka Premium Festive Dry Fruits Combo 400 gm Gift Box (B0CGVDPJ8J)', 'pm', 'packaging', 'festival box', 0.000, 'va', 0.050),
(93, 94376966, 'Wet Dates Red Sayar', 'rm', 'dates', 'red sayar', 1.000, 'bulk', 0.050);

UPDATE sku_in SET name_key = UPPER(REGEXP_REPLACE(BTRIM(particulars), '\s+', ' ', 'g'));

-- 1. Articles already in all_sku: bring their fields up to the file's.
UPDATE all_sku AS a
   SET item_type  = i.item_type,
       item_group = COALESCE(i.item_group, a.item_group),
       sub_group  = COALESCE(i.sub_group,  a.sub_group),
       uom        = COALESCE(i.uom,        a.uom),
       sale_group = COALESCE(i.sale_group, a.sale_group),
       gst        = COALESCE(i.gst,        a.gst)
  FROM sku_in AS i
 WHERE UPPER(REGEXP_REPLACE(BTRIM(a.particulars), '\s+', ' ', 'g')) = i.name_key
   AND (a.item_type, a.item_group, a.sub_group, a.uom, a.sale_group, a.gst)
       IS DISTINCT FROM
       (i.item_type, COALESCE(i.item_group, a.item_group), COALESCE(i.sub_group, a.sub_group),
        COALESCE(i.uom, a.uom), COALESCE(i.sale_group, a.sale_group), COALESCE(i.gst, a.gst));

-- 2. New articles, under the file's sku_id when that id is free.
INSERT INTO all_sku (sku_id, particulars, item_type, item_group, sub_group, uom, sale_group, gst)
SELECT i.sku_id, i.particulars, i.item_type, i.item_group, i.sub_group, i.uom, i.sale_group, i.gst
  FROM sku_in AS i
 WHERE NOT EXISTS (SELECT 1 FROM all_sku AS a
                    WHERE UPPER(REGEXP_REPLACE(BTRIM(a.particulars), '\s+', ' ', 'g')) = i.name_key)
   AND NOT EXISTS (SELECT 1 FROM all_sku AS a WHERE a.sku_id = i.sku_id)
 ORDER BY i.xl_row;

-- ── Check: every file article should now be in all_sku with the file's values
SELECT COUNT(*) AS file_rows,
       COUNT(a.sku_id) AS in_all_sku,
       COUNT(a.sku_id) FILTER (WHERE a.sku_id = i.sku_id) AS under_file_sku_id,
       COUNT(a.sku_id) FILTER (WHERE a.sku_id <> i.sku_id) AS under_other_sku_id,
       COUNT(a.sku_id) FILTER (WHERE a.item_type = i.item_type
                                 AND a.item_group IS NOT DISTINCT FROM COALESCE(i.item_group, a.item_group)
                                 AND a.sub_group  IS NOT DISTINCT FROM COALESCE(i.sub_group,  a.sub_group)
                                 AND a.uom        IS NOT DISTINCT FROM COALESCE(i.uom,        a.uom)
                                 AND a.sale_group IS NOT DISTINCT FROM COALESCE(i.sale_group, a.sale_group)
                                 AND a.gst        IS NOT DISTINCT FROM COALESCE(i.gst,        a.gst)) AS matching_file
  FROM sku_in AS i
  LEFT JOIN all_sku AS a
         ON UPPER(REGEXP_REPLACE(BTRIM(a.particulars), '\s+', ' ', 'g')) = i.name_key;

-- Not added because the file's sku_id is another article's (expect none)
SELECT i.xl_row, i.sku_id, i.particulars AS file_article, o.particulars AS article_holding_that_id
  FROM sku_in AS i
  JOIN all_sku AS o ON o.sku_id = i.sku_id
 WHERE UPPER(REGEXP_REPLACE(BTRIM(o.particulars), '\s+', ' ', 'g')) <> i.name_key
   AND NOT EXISTS (SELECT 1 FROM all_sku AS a
                    WHERE UPPER(REGEXP_REPLACE(BTRIM(a.particulars), '\s+', ' ', 'g')) = i.name_key)
 ORDER BY i.xl_row;

COMMIT;
