-- 162_carton_label_mrp_optional.sql — a carton label row no longer needs an MRP.
--
-- Migration 143 made the MRP compulsory on a DMart-brand row
-- (ck_carton_label_mrp_brand: "no MRP, no sticker"), and the service asked for
-- one on a Trent MRP row as well. Labels whose MRP is not known yet could not
-- be saved at all. From 22 Dec 2026 the MRP is optional on every layout: the
-- row saves without it and its sticker prints without the MRP line.
--
-- This drops the one database check that enforced it. Nothing else changes:
--   * ck_carton_label_mrp stays (an MRP that IS given must be more than 0);
--   * no row is touched, so every MRP already stored stays as it is.
--
-- Until this has been run, saving a DMart-brand row with a blank MRP fails on
-- the old check; every other save works as before. Safe to run again.

ALTER TABLE carton_label_master
    DROP CONSTRAINT IF EXISTS ck_carton_label_mrp_brand;
