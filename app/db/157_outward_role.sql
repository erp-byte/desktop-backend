-- ===========================================================================
-- 157_outward_role.sql
-- The Outward role and its grants.
--
-- Asked for on 21 Dec 2026. Outward (156_outward.sql: boxes scanned out against
-- an invoice) has been admin-only: 156 made the two `outward` permissions and
-- granted them to admins and nobody else. This gives the module a role of its
-- own, so the people who send goods out can work it without being made admins.
--
-- THE ROLE: `outward`, with both module-level permissions:
--   view     see outwards and their boxes
--   create   open an outward, save and remove its scanned boxes
-- Nothing outside the module: the role is is_admin = FALSE and holds only these
-- two. No allowed_* arrays: an outward has no entity, warehouse or floor to
-- scope by.
--
-- WHO GETS IN AFTERWARDS
--   * admins - as before (check_permission passes them on their flag).
--   * anyone given the `outward` role. A user can hold several roles, so it is
--     added on the admin screen (Users) next to whatever they already have.
--   * nobody else. No user is given the role by this file.
--
-- THE WEB APP names this role too (frontend lib/modules.tsx: the Outward tile's
-- allowedRoles and ROLE_MODULE_ADDS), which is what puts the tile on the
-- holder's modules page. The name must stay `outward`. Granting the two
-- permissions to some OTHER role on the admin screen lets that role call the
-- API but does not show it the tile.
--
-- The two permissions are made by 156. They are repeated here under the same
-- NULL-safe NOT EXISTS guard (the UNIQUE treats NULL sub_module as distinct, so
-- ON CONFLICT alone would duplicate rows), so this file grants them whichever
-- order the two are run in. Idempotent; one transaction.
-- ===========================================================================

BEGIN;

-- -- The role ---------------------------------------------------------------
INSERT INTO auth_role (role_name, description, is_admin)
SELECT 'outward',
       'Outward - open an outward against an invoice, scan and weigh its boxes',
       FALSE
 WHERE NOT EXISTS (SELECT 1 FROM auth_role WHERE role_name = 'outward');

-- -- The permissions (already there once 156 has run) ------------------------
INSERT INTO auth_permission (module, sub_module, sub_sub_module, action, description)
SELECT v.module, NULL, NULL, v.action, v.description
  FROM (VALUES
      ('outward', 'view',   'See outwards and the boxes scanned against them'),
      ('outward', 'create', 'Open an outward, and save or remove its scanned boxes')
  ) AS v(module, action, description)
 WHERE NOT EXISTS (
        SELECT 1 FROM auth_permission p
         WHERE p.module = v.module
           AND p.sub_module IS NULL
           AND p.sub_sub_module IS NULL
           AND p.action = v.action);

-- -- The grants: the role gets both ------------------------------------------
INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  CROSS JOIN auth_permission p
 WHERE r.role_name = 'outward'
   AND p.module = 'outward'
   AND p.sub_module IS NULL
   AND p.sub_sub_module IS NULL
   AND p.action IN ('view', 'create')
   AND NOT EXISTS (SELECT 1 FROM auth_role_permission x
                    WHERE x.role_id = r.role_id AND x.permission_id = p.permission_id);

COMMIT;
