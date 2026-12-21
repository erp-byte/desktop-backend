-- 153_bom_tolerance_eight_decimals.sql — bom_header.allowed_balance_tolerance_pct
-- from NUMERIC(5,4) to NUMERIC(9,8).
--
-- WHY: the value is a FRACTION (0.0001 = 0.01 %), compared in
-- jc_accounting_v2 as abs(diff) / total_input <= tolerance. At 4 decimals the
-- smallest non-zero tolerance is 0.0001; typing 0.00001 in the BOM form was
-- accepted and silently stored as 0.0000, which is not "tighter", it is "only
-- an exact balance closes". Eight decimals holds down to 0.00000001.
--
-- SAFE: no view, rule or trigger depends on the column (checked on RDS
-- 20 Dec 2026). Raising the scale is lossless: every stored value keeps its
-- meaning (0.0001 reads back as 0.00010000). The NOT NULL and the DEFAULT are
-- untouched. bom_header is ~2.3k rows, so the rewrite under the ACCESS
-- EXCLUSIVE lock is brief. Re-running is a no-op.
--
-- The integer part stays one digit (max 9.99999999) as before; the API keeps
-- refusing anything above 1 (bom_write_service.MAX_TOLERANCE).

ALTER TABLE bom_header
    ALTER COLUMN allowed_balance_tolerance_pct TYPE NUMERIC(9,8);

COMMENT ON COLUMN bom_header.allowed_balance_tolerance_pct IS
    'R9 closure-gate tolerance, a FRACTION: abs(balance_diff) / total_input_qty must be <= this to close a job card (0.0001 = 0.01 pct). NUMERIC(9,8) since migration 153.';
