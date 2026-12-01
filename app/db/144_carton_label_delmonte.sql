-- 144_carton_label_delmonte.sql — Del Monte carton stickers in the carton label master.
--
-- WHAT: lets carton_label_master (migration 143) hold Del Monte Foods' carton
-- sticker (Candor_Medjoul_Large_500g_Label_4x4.svg, 1 Dec 2026): a new customer
-- 'delmonte', a new layout 'delmonte', and the blocks that layout prints which
-- 143 had no columns for — "Marketed by" (name, address, FSSAI licence),
-- "Packed at" (name, address, FSSAI licence) and the storage instructions.
-- "Imported by", country of origin, EAN-13, pack, packets and shelf life reuse
-- 143's columns.
--
-- Every one of those is per article and editable on Production -> Carton Labels:
-- the Medjoul label is the template the screen pre-fills a new Del Monte article
-- with, and each article (prunes, Zahidi / Fard / choco dates, …) changes its
-- title, importer, origin, storage, EAN, pack and shelf life there.
--
-- No rows are seeded: none of Del Monte's articles carries the Medjoul label's
-- name in the ERP yet, and a row only prints when its name is the job card's.
--
-- DEPLOY: run BEFORE the backend that writes the new columns (a Del Monte save
-- would fail on them). Idempotent: ADD COLUMN IF NOT EXISTS; each CHECK is
-- dropped and re-added, so a re-run lands in the same state.

BEGIN;

ALTER TABLE carton_label_master
    ADD COLUMN IF NOT EXISTS marketer_name     TEXT,
    ADD COLUMN IF NOT EXISTS marketer_address  TEXT,
    ADD COLUMN IF NOT EXISTS marketer_fssai    TEXT,
    ADD COLUMN IF NOT EXISTS packer_name       TEXT,
    ADD COLUMN IF NOT EXISTS packer_address    TEXT,
    ADD COLUMN IF NOT EXISTS packer_fssai      TEXT,
    ADD COLUMN IF NOT EXISTS storage_text      TEXT;

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_customer;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_customer
    CHECK (customer_key IN ('dmart', 'delmonte'));

ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_format;
ALTER TABLE carton_label_master ADD CONSTRAINT ck_carton_label_format
    CHECK (label_format IN ('dmart_brand', 'imported', 'delmonte'));

COMMIT;
