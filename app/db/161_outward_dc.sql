-- ===========================================================================
-- 161_outward_dc.sql
-- Outward: what its delivery challan and gate pass print.
--
-- Asked for on 21 Dec 2026. An outward (156_outward.sql) can now print a
-- delivery challan with a tear-off gate pass, in the format the inter-unit
-- transfer prints. A transfer goes from one of our sites to another, so its
-- challan reads both from the site table. An outward goes to a CUSTOMER, and
-- the outward recorded neither the customer nor the site the goods leave from.
-- Print DC asks for them once and keeps them here, so a reprint reads the same:
--
--   customer_name     who the goods go to (the challan's TO)
--   customer_address  the customer's address, as typed (may be several lines)
--   from_site         our site the goods leave from, by its canonical name in
--                     app/core/sites.json ('W202', 'A185', 'Savla D-39' ...);
--                     the challan prints that site's name and address
--
-- All three are NULL until Print DC is first used on the outward. No
-- permission changes: saving them needs `outward` create, printing needs view.
--
-- The backend reads these columns apart from the rest of the outward, so the
-- Outward screens keep working whichever of this file and the backend goes in
-- first; only Print DC answers "run migration 161" until this has been run.
-- One statement. Safe to run again.
-- ===========================================================================

ALTER TABLE public.outward
    ADD COLUMN IF NOT EXISTS customer_name    text,
    ADD COLUMN IF NOT EXISTS customer_address text,
    ADD COLUMN IF NOT EXISTS from_site        text;

COMMENT ON COLUMN public.outward.customer_name IS
    'Who the goods go to: the TO on the delivery challan. NULL until Print DC is first used. Migration 161.';
COMMENT ON COLUMN public.outward.customer_address IS
    'The customer''s address as typed for the delivery challan. Migration 161.';
COMMENT ON COLUMN public.outward.from_site IS
    'Our site the goods leave from, by its canonical name in app/core/sites.json: the FROM on the delivery challan. Migration 161.';
