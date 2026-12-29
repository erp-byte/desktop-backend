-- 165_stock_take_duplicate_issue_reversal.sql
--
-- Reverse the hand-posted Stock Take issues that duplicate a floor requisition
-- issue, and keep a log of each one.
--
-- WHY. Since 23 Dec 2026, pressing Issue on a floor requisition takes the
-- material off the store in Stock Take by itself ("Issued on floor requisition
-- <no> to <floor> for <job card / process order>"). The store kept posting the
-- same issue by hand as well ("Issued To 1st Floor"), so the stock went out
-- twice and lines went below zero. Seen on the local copy (data to 24 Dec),
-- W202 Store:
--   ANJEER 1*2       hand 210 kg 23 Dec 10:36, requisition 210 kg 10:37
--   HAZELNUT KERNAL  hand  80 kg 22 Dec 18:47, requisitions 76.4 kg 23 Dec
--   PISTA KERNEL     hand 160 kg 22 Dec 18:47, requisitions 252 kg 23 Dec
--
-- WHAT IT DOES. The ledger is append-only, so nothing is edited or deleted.
-- Each duplicate hand entry gets a REVERSAL row (an ADDITION of the same units
-- and kg, reverses_txn_id = the hand entry, is_reversal = TRUE), and the day's
-- ADJUSTMENT row in new_stock_entries is moved by the same amount, exactly as
-- transactions_service.create_transaction does for a reversal posted on screen.
-- The hand entry stays in the ledger; stocktake_duplicate_issue_fix records
-- what was reversed, against which requisition issues, and what was left alone.
--
-- WHICH HAND ENTRIES. All of these must hold:
--   * a SUBTRACTION, not a reversal, not already reversed, not a floor
--     requisition or Material In posting;
--   * same article, same store place (warehouse + floor) and stock type as one
--     or more floor requisition issues;
--   * its reason names the floor the requisition went to ("1st Floor" = First
--     Floor, "Tarrace" = Terrace, ...; First Floor does not match First Floor
--     Mezz) and reads as an issue ("Issued", "Issude", "to", "send", ...);
--   * posted within 36 hours before or after those requisition issues;
--   * no more kg than those requisition issues (5% leeway; 80 kg by hand
--     against 76.4 kg on requisitions passes), counting what earlier hand
--     entries in this run already used up.
-- A hand entry that names the floor and time but is larger than the requisition
-- issues is NOT reversed; it is logged as 'not_reversed' to be checked by hand.
--
-- ONCE. It runs at server start through app/db/startup_migrations.py (listed in
-- STARTUP_MIGRATIONS). Running it again changes nothing: a reversed entry cannot
-- be reversed twice (uq_stk_txn_reverses) and a logged one is skipped.
-- Preview on any database, rolled back: scripts/preview_duplicate_issue_fix.py.
--
-- No BEGIN / COMMIT: the startup runner runs the file in its own transaction.

CREATE TABLE IF NOT EXISTS stocktake_duplicate_issue_fix (
    id                   BIGSERIAL     PRIMARY KEY,
    manual_txn_id        BIGINT        NOT NULL UNIQUE REFERENCES stocktake_transactions(txn_id),
    manual_txn_code      TEXT          NULL,
    status               TEXT          NOT NULL CHECK (status IN ('reversed', 'not_reversed')),
    reversal_txn_id      BIGINT        NULL REFERENCES stocktake_transactions(txn_id),
    reversal_txn_code    TEXT          NULL,
    note                 TEXT          NOT NULL,
    item_name            TEXT          NOT NULL,
    warehouse            TEXT          NOT NULL,
    location             TEXT          NOT NULL,
    stock_type           TEXT          NOT NULL,
    to_floor             TEXT          NOT NULL,
    manual_units         NUMERIC(15,3) NOT NULL,
    manual_kg            NUMERIC(15,3) NOT NULL,
    manual_reason        TEXT          NOT NULL,
    manual_by            TEXT          NOT NULL,
    manual_at            TIMESTAMPTZ   NOT NULL,
    requisition_nos      TEXT[]        NOT NULL,
    requisition_txn_ids  BIGINT[]      NOT NULL,
    requisition_kg       NUMERIC(15,3) NOT NULL,
    fixed_by             TEXT          NOT NULL,
    fixed_at             TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT stk_dupfix_reversal_matches_status
        CHECK ((status = 'reversed') = (reversal_txn_id IS NOT NULL))
);

COMMENT ON TABLE stocktake_duplicate_issue_fix IS
    'Hand-posted Stock Take issues that duplicated a floor requisition issue '
    '(165_stock_take_duplicate_issue_reversal.sql): reversed ones point at their '
    'reversal row; not_reversed ones were larger than the requisition issues and '
    'are left for a person to check. The hand entries themselves stay in '
    'stocktake_transactions.';

-- Floor text, comparable across spellings: lower case, words only, padded with
-- spaces so a match is always a whole word ("1st Floor" -> " first floor ").
CREATE OR REPLACE FUNCTION pg_temp.stk_dupfix_norm(t TEXT) RETURNS TEXT
LANGUAGE sql IMMUTABLE AS $f$
    SELECT ' ' || btrim(regexp_replace(
        regexp_replace(regexp_replace(regexp_replace(regexp_replace(
        regexp_replace(regexp_replace(regexp_replace(
            lower(regexp_replace(coalesce(t, ''), '[^A-Za-z0-9]+', ' ', 'g')),
            '\m1\s*st\M', 'first', 'g'),
            '\m2\s*nd\M', 'second', 'g'),
            '\m3\s*rd\M', 'third', 'g'),
            '\m(tarrace|terace|terrece|tarace|terrac)\M', 'terrace', 'g'),
            '\m(basment|besment|basemnt|basemant|bsement)\M', 'basement', 'g'),
            '\m(mezzanine|mezanine|mezz|mez)\M', 'mezz', 'g'),
            '\mbar line\M', 'barline', 'g'),
        '\s+', ' ', 'g')) || ' '
$f$;

-- The floor requisition issues still standing (not reversed).
DROP TABLE IF EXISTS pg_temp.stk_dupfix_req;
CREATE TEMP TABLE stk_dupfix_req ON COMMIT DROP AS
SELECT t.txn_id,
       t.created_at,
       t.qty_kg,
       UPPER(BTRIM(t.item_name))                           AS k_item,
       REPLACE(UPPER(BTRIM(t.warehouse)), '-', '')         AS k_wh,
       UPPER(BTRIM(t.location))                            AS k_fl,
       COALESCE(t.stock_type, 'Fresh Stock')               AS k_stock,
       (regexp_match(t.reason, '^Issued on floor requisition (\S+) to '))[1]  AS req_no,
       BTRIM((regexp_match(t.reason, '^Issued on floor requisition \S+ to (.+) for '))[1]) AS to_floor,
       pg_temp.stk_dupfix_norm(
           (regexp_match(t.reason, '^Issued on floor requisition \S+ to (.+) for '))[1]) AS floor_key
  FROM stocktake_transactions t
 WHERE t.operation = 'SUBTRACTION'
   AND NOT t.is_reversal
   AND t.reason LIKE 'Issued on floor requisition % to % for %'
   AND NOT EXISTS (SELECT 1 FROM stocktake_transactions x WHERE x.reverses_txn_id = t.txn_id);

DELETE FROM stk_dupfix_req WHERE floor_key IS NULL OR BTRIM(floor_key) = '';

DO $$
DECLARE
    m          RECORD;
    req_ids    BIGINT[];
    req_nos    TEXT[];
    req_kg     NUMERIC;
    req_floor  TEXT;
    used_kg    NUMERIC;
    rev_id     BIGINT;
    rev_code   TEXT;
    n_rev      INT := 0;
    n_left     INT := 0;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM stk_dupfix_req) THEN
        RAISE NOTICE 'duplicate issue fix: no floor requisition issues, nothing to do';
        RETURN;
    END IF;

    FOR m IN
        SELECT t.*,
               UPPER(BTRIM(t.item_name))                   AS k_item,
               REPLACE(UPPER(BTRIM(t.warehouse)), '-', '') AS k_wh,
               UPPER(BTRIM(t.location))                    AS k_fl,
               COALESCE(t.stock_type, 'Fresh Stock')       AS k_stock,
               pg_temp.stk_dupfix_norm(t.reason)           AS reason_key
          FROM stocktake_transactions t
         WHERE t.operation = 'SUBTRACTION'
           AND NOT t.is_reversal
           AND t.reason NOT ILIKE 'issued on floor requisition%'
           AND t.reason NOT ILIKE 'material in%'
           AND t.created_at >= (SELECT MIN(created_at) - interval '36 hours' FROM stk_dupfix_req)
           AND NOT EXISTS (SELECT 1 FROM stocktake_transactions x WHERE x.reverses_txn_id = t.txn_id)
           AND NOT EXISTS (SELECT 1 FROM stocktake_duplicate_issue_fix f WHERE f.manual_txn_id = t.txn_id)
         ORDER BY t.created_at, t.txn_id
    LOOP
        -- Reads as an issue, not a sale, return or correction.
        CONTINUE WHEN m.reason_key !~ '\m(iss\w*|isu\w*|send|sent|given|transfer\w*|to)\M';

        SELECT array_agg(r.txn_id ORDER BY r.created_at, r.txn_id),
               array_agg(DISTINCT r.req_no),
               COALESCE(SUM(r.qty_kg), 0),
               MIN(r.to_floor)
          INTO req_ids, req_nos, req_kg, req_floor
          FROM stk_dupfix_req r
         WHERE r.k_item = m.k_item AND r.k_wh = m.k_wh AND r.k_fl = m.k_fl AND r.k_stock = m.k_stock
           AND r.created_at BETWEEN m.created_at - interval '36 hours'
                                AND m.created_at + interval '36 hours'
           AND position(r.floor_key IN m.reason_key) > 0
           -- First Floor is not First Floor Mezz.
           AND (r.floor_key LIKE '% mezz %'
                OR position(rtrim(r.floor_key) || ' mezz ' IN m.reason_key) = 0);

        CONTINUE WHEN req_ids IS NULL;

        -- What earlier hand entries in this run already used of these issues.
        SELECT COALESCE(SUM(f.manual_kg), 0) INTO used_kg
          FROM stocktake_duplicate_issue_fix f
         WHERE f.status = 'reversed' AND f.requisition_txn_ids && req_ids;

        IF m.qty_kg <= (req_kg - used_kg) * 1.05 + 0.0005 THEN
            INSERT INTO stocktake_transactions
                (item_name, sku_id, is_new_article, material_type, item_category,
                 item_subcategory, stock_type, units, qty_kg, operation, reason,
                 warehouse, location, reverses_txn_id, is_reversal,
                 created_by, created_by_user_id)
            VALUES
                (m.item_name, m.sku_id, m.is_new_article, m.material_type, m.item_category,
                 m.item_subcategory, m.k_stock, m.units, m.qty_kg, 'ADDITION',
                 format('Reversal of hand entry %s ("%s"): the same material was issued on floor requisition %s',
                        COALESCE(m.txn_code, m.txn_id::text), m.reason, array_to_string(req_nos, ', ')),
                 m.warehouse, m.location, m.txn_id, TRUE,
                 'Duplicate issue fix', NULL)
            RETURNING txn_id, txn_code INTO rev_id, rev_code;

            -- The day's ADJUSTMENT row, as transactions_service.write_back_entry
            -- writes it. The ON CONFLICT target must match uq_nse_adjustment_day
            -- character for character.
            INSERT INTO new_stock_entries
                (item_name, item_type, item_category, item_subcategory,
                 floor_name, warehouse, total_quantity, unit_uom, total_weight,
                 entered_by, authority, stock_type, status, source_kind,
                 verified, verified_by, verified_at, is_checked,
                 created_at, updated_at)
            VALUES
                (m.item_name, NULLIF(m.material_type, ''), NULLIF(m.item_category, ''),
                 NULLIF(m.item_subcategory, ''), m.location, m.warehouse, m.units, 0, m.qty_kg,
                 'Duplicate issue fix', 'Console adjustment', m.k_stock, 'submitted', 'ADJUSTMENT',
                 FALSE, NULL, NULL, TRUE,
                 now(), now())
            ON CONFLICT (((created_at AT TIME ZONE 'Asia/Kolkata')::date),
                         UPPER(BTRIM(item_name)),
                         UPPER(BTRIM(COALESCE(warehouse, ''))),
                         UPPER(BTRIM(COALESCE(floor_name, ''))), stock_type)
                    WHERE source_kind = 'ADJUSTMENT'
            DO UPDATE SET
                total_quantity = new_stock_entries.total_quantity + EXCLUDED.total_quantity,
                total_weight   = new_stock_entries.total_weight   + EXCLUDED.total_weight,
                updated_at     = now(),
                verified       = FALSE,
                verified_by    = NULL,
                verified_at    = NULL;

            INSERT INTO stocktake_duplicate_issue_fix
                (manual_txn_id, manual_txn_code, status, reversal_txn_id, reversal_txn_code, note,
                 item_name, warehouse, location, stock_type, to_floor,
                 manual_units, manual_kg, manual_reason, manual_by, manual_at,
                 requisition_nos, requisition_txn_ids, requisition_kg, fixed_by)
            VALUES
                (m.txn_id, m.txn_code, 'reversed', rev_id, rev_code,
                 format('%s kg by hand, %s kg on floor requisition issues', m.qty_kg, req_kg),
                 m.item_name, m.warehouse, m.location, m.k_stock, req_floor,
                 m.units, m.qty_kg, m.reason, m.created_by, m.created_at,
                 req_nos, req_ids, req_kg, '165_stock_take_duplicate_issue_reversal.sql');
            n_rev := n_rev + 1;
        ELSE
            INSERT INTO stocktake_duplicate_issue_fix
                (manual_txn_id, manual_txn_code, status, reversal_txn_id, reversal_txn_code, note,
                 item_name, warehouse, location, stock_type, to_floor,
                 manual_units, manual_kg, manual_reason, manual_by, manual_at,
                 requisition_nos, requisition_txn_ids, requisition_kg, fixed_by)
            VALUES
                (m.txn_id, m.txn_code, 'not_reversed', NULL, NULL,
                 format('%s kg by hand is more than the %s kg left on the floor requisition issues it matches; check by hand',
                        m.qty_kg, req_kg - used_kg),
                 m.item_name, m.warehouse, m.location, m.k_stock, req_floor,
                 m.units, m.qty_kg, m.reason, m.created_by, m.created_at,
                 req_nos, req_ids, req_kg, '165_stock_take_duplicate_issue_reversal.sql');
            n_left := n_left + 1;
        END IF;
    END LOOP;

    RAISE NOTICE 'duplicate issue fix: % hand entries reversed, % left to check by hand', n_rev, n_left;
END
$$;

DROP FUNCTION pg_temp.stk_dupfix_norm(TEXT);
