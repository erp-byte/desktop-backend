-- 164_stock_take_cold_report_upload.sql — who may upload the cold storage report.
--
-- From 28 Dec 2026 the Savla / Rishi cold storage report is uploaded on the Stock
-- Take page (POST /api/v1/stock-take/cold-report/*) instead of being run through
-- scripts/gen_cold_storage_load.py by hand. An upload replaces the whole cold
-- storage position (every article at Savla, Savla Bond, Rishi, Eskimo, PM Cold)
-- and mails the stock summary to everyone on the list, so it gets an action of
-- its own:
--
--   stock_take / upload   NEW. Preview and load the report, send its mail again,
--                         see the list of loads. inventory_manager and admin.
--
-- Not folded into `create`: the stock_take role holds create to post adjustments
-- on its own floors, and must not be able to replace the cold stores' stock.
-- Not folded into `approve` either: that is the floor-check sign-off (142), and a
-- role later given it for that would get this too.
--
-- inventory_manager also needs stock_take / view to open the Stock Take page;
-- 142 granted it, and it is granted again here (no-op if there) so this file does
-- not depend on 142 having been run.
--
-- Admins bypass check_permission, so for them the upload works before this is
-- run; the admin row only makes the permission matrix show it. Inventory
-- managers get a 403 until it is run.
--
-- Catalog insert uses the NULL-safe NOT EXISTS guard from 108 (the UNIQUE treats
-- a NULL sub_module as distinct, so ON CONFLICT alone would duplicate rows).
-- Safe to run again. No BEGIN / COMMIT here: the server applies it once at
-- startup, in its own transaction (app/db/startup_migrations.py), and
-- scratch/apply_migration_164.py can still run it by hand.

INSERT INTO auth_permission (module, sub_module, sub_sub_module, action, description)
SELECT 'stock_take', NULL, NULL, 'upload',
       'Upload the Savla / Rishi cold storage report into Stock Take and send the stock summary mail'
 WHERE NOT EXISTS (
        SELECT 1 FROM auth_permission p
         WHERE p.module = 'stock_take'
           AND p.sub_module IS NULL
           AND p.sub_sub_module IS NULL
           AND p.action = 'upload');

INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  CROSS JOIN auth_permission p
 WHERE p.module = 'stock_take'
   AND p.sub_module IS NULL
   AND p.sub_sub_module IS NULL
   AND (
        (r.role_name = 'inventory_manager' AND p.action IN ('view', 'upload'))
        -- Admins bypass check_permission; the row makes the admin matrix show it.
     OR (r.is_admin AND p.action = 'upload')
   )
   AND NOT EXISTS (SELECT 1 FROM auth_role_permission x
                    WHERE x.role_id = r.role_id AND x.permission_id = p.permission_id);
