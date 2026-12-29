-- ===========================================================================
-- 166_projections.sql
-- Projections: what a customer is expected to buy, by article, kg and value.
--
-- Asked for on 29 Dec 2026: a new module, Projections, where projections are
-- created, listed, edited and deleted. Each one records five things:
--
--   projection_id   an 8-digit number, made by the server
--   customer_name   as typed
--   article_name    picked from the article master (all_sku), saved in the
--                   master's spelling, with its sku_id and item_type beside it
--   quantity_kg     kg, more than 0
--   value_inr       rupees, 0 or more
--
-- plus who made it and when, who last changed it and when, and, once deleted,
-- who deleted it and when. Delete is soft: the row stays with deleted_at set
-- and drops out of every read (app/modules/projections/services), so a
-- mistaken delete can be put back by clearing deleted_at.
--
-- No foreign key to all_sku: the master is reloaded from Tally, and a
-- projection keeps its own copy of the article name either way.
--
-- PERMISSIONS (module 'projections', module level):
--   view     see projections, and search the article master to pick from
--   create   save a new projection
--   edit     change a projection's customer, article, quantity or value
--   delete   delete a projection
--
-- THE ROLE: `projections`, with all four. is_admin = FALSE, no allowed_*
-- arrays (a projection has no entity, warehouse or floor to scope by), and no
-- user is given it here: it is ticked on Admin -> Users next to whatever else
-- the person holds. Admin roles get the four rows too, by the is_admin flag,
-- so the permission matrix shows them (admins pass check_permission anyway).
--
-- THE WEB APP names the role too (frontend lib/modules.tsx: the Projections
-- tile's allowedRoles and ROLE_MODULE_ADDS), which is what puts the tile on the
-- holder's modules page. The name must stay `projections`.
--
-- Catalog rows use the NULL-safe NOT EXISTS guard from 108 (the UNIQUE treats
-- a NULL sub_module as distinct, so ON CONFLICT alone would duplicate rows).
-- Safe to run again. No BEGIN / COMMIT: the server applies it once at start,
-- in its own transaction (app/db/startup_migrations.py).
-- ===========================================================================

CREATE TABLE IF NOT EXISTS public.projection (
    projection_id        bigint         PRIMARY KEY,          -- 8-digit app id
    customer_name        text           NOT NULL,
    sku_id               integer,                             -- all_sku.sku_id when saved
    article_name         text           NOT NULL,             -- all_sku.particulars when saved
    item_type            text,                                -- all_sku.item_type when saved
    quantity_kg          numeric(15,3)  NOT NULL,
    value_inr            numeric(15,2)  NOT NULL,
    created_by           text           NOT NULL,
    created_by_user_id   integer,
    created_at           timestamptz    NOT NULL DEFAULT now(),
    updated_by           text,
    updated_by_user_id   integer,
    updated_at           timestamptz,
    deleted_by           text,
    deleted_by_user_id   integer,
    deleted_at           timestamptz,
    CONSTRAINT chk_projection_id       CHECK (projection_id BETWEEN 10000000 AND 99999999),
    CONSTRAINT chk_projection_customer CHECK (BTRIM(customer_name) <> ''),
    CONSTRAINT chk_projection_article  CHECK (BTRIM(article_name) <> ''),
    CONSTRAINT chk_projection_quantity CHECK (quantity_kg > 0),
    CONSTRAINT chk_projection_value    CHECK (value_inr >= 0)
);

-- The list: live rows, newest first.
CREATE INDEX IF NOT EXISTS ix_projection_live_created
    ON public.projection (created_at DESC, projection_id DESC)
 WHERE deleted_at IS NULL;

-- -- The permissions -------------------------------------------------------
INSERT INTO auth_permission (module, sub_module, sub_sub_module, action, description)
SELECT v.module, NULL, NULL, v.action, v.description
  FROM (VALUES
      ('projections', 'view',   'See projections and search the article master to pick from'),
      ('projections', 'create', 'Save a new projection'),
      ('projections', 'edit',   'Change a projection''s customer, article, quantity or value'),
      ('projections', 'delete', 'Delete a projection')
  ) AS v(module, action, description)
 WHERE NOT EXISTS (
        SELECT 1 FROM auth_permission p
         WHERE p.module = v.module
           AND p.sub_module IS NULL
           AND p.sub_sub_module IS NULL
           AND p.action = v.action);

-- -- The role --------------------------------------------------------------
INSERT INTO auth_role (role_name, description, is_admin)
SELECT 'projections',
       'Projections - create, edit and delete customer projections (article, kg, INR)',
       FALSE
 WHERE NOT EXISTS (SELECT 1 FROM auth_role WHERE role_name = 'projections');

-- -- The grants: the role and admin roles get all four -----------------------
INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  CROSS JOIN auth_permission p
 WHERE (r.role_name = 'projections' OR r.is_admin)
   AND p.module = 'projections'
   AND p.sub_module IS NULL
   AND p.sub_sub_module IS NULL
   AND p.action IN ('view', 'create', 'edit', 'delete')
   AND NOT EXISTS (SELECT 1 FROM auth_role_permission x
                    WHERE x.role_id = r.role_id AND x.permission_id = p.permission_id);
