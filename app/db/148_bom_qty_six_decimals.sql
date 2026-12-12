-- 148_bom_qty_six_decimals.sql — bom_line.quantity_per_unit, and the two
-- per-plan override tables that copy it, from NUMERIC(15,3) to NUMERIC(15,6).
--
-- WHY: a BOM quantity is per FG UNIT whenever the FG is a pack or a piece
-- (all_sku.uom <> 1, see job_card_v2.resolve_bom_multiplier), so bar-line BOMs
-- hold per-bar amounts such as 0.0001 kg NASURE 19 in a 35 g bar or 0.0004 kg
-- instant coffee in a 20 g date bite. At 3 decimals those stored as 0.000 (the
-- planner indents nothing) or rounded to 0.001 (2.5x too much). On Zydus's
-- 16,000 cartons x 12 date bites that is ~77 kg of coffee never indented and
-- pista over-counted by ~27%. Six decimals is a milligram per unit.
--
-- SAFE: no view, rule or trigger depends on bom_line.quantity_per_unit (checked
-- on RDS 12 Dec 2026; fulfillment_bom_override_v2 has only its updated_at touch
-- trigger, which ALTER TYPE does not fire). Raising the scale is lossless.
-- bom_line is ~7.5k rows and both override tables were empty, so the rewrite
-- under the ACCESS EXCLUSIVE lock is brief. Re-running is a no-op.
--
-- DEPLOY ORDER: run this BEFORE deploying the backend that lowers
-- bom_write_service.MIN_QTY_PER_UNIT to 0.000001. Against the old column the
-- new API would accept 0.0004 and store 0.000 — exactly the silent zero the
-- validation exists to stop.

ALTER TABLE bom_line
    ALTER COLUMN quantity_per_unit TYPE NUMERIC(15,6);

ALTER TABLE fulfillment_bom_override
    ALTER COLUMN quantity_per_unit TYPE NUMERIC(15,6);

ALTER TABLE fulfillment_bom_override_v2
    ALTER COLUMN quantity_per_unit TYPE NUMERIC(15,6);

COMMENT ON COLUMN bom_line.quantity_per_unit IS
    'Material per ONE FG unit (per piece/pack when all_sku.uom <> 1, else per kg). NUMERIC(15,6) since migration 148.';
