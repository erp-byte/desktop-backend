-- 145_po_search_indexes.sql — indexes for the PO list's search box.
--
-- WHAT: the search box on Material In and PO Upload (GET /api/v1/po?search=)
-- finds a PO by any part of its PO number, its transaction number or one of
-- its articles (po_line.particulars), whatever the case: ILIKE '%text%'. A
-- plain B-tree index cannot serve a match in the middle of the text; a trigram
-- (pg_trgm) GIN index can, once the text typed is 3 characters or more. One
-- index each on po_header.po_number, po_header.transaction_no and
-- po_line.particulars.
--
-- DEPLOY: before or after the backend, either works; the search runs without
-- these indexes, only slower as the tables grow. Idempotent (IF NOT EXISTS),
-- so a re-run changes nothing. pg_trgm ships with PostgreSQL and is a trusted
-- extension from PostgreSQL 13 on, RDS included, so the database owner can
-- create it. Plain CREATE INDEX, not CONCURRENTLY (which cannot run inside a
-- transaction): while each index builds, saves to po_header / po_line wait,
-- so run it when no one is uploading POs or entering boxes.

BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_po_header_po_number_trgm
    ON po_header USING gin (po_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_po_header_transaction_no_trgm
    ON po_header USING gin (transaction_no gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_po_line_particulars_trgm
    ON po_line USING gin (particulars gin_trgm_ops);

COMMIT;
