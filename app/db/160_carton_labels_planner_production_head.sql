-- 160_carton_labels_planner_production_head.sql — the planner and the production
-- head get Production -> Carton Labels (the carton label master).
--
-- Until now only admins held production.carton_labels.* (143 granted admin and
-- left the rest to Roles & Permissions). Both roles now get the three actions
-- the section has:
--
--   view    open the section and see the master
--   create  add an article
--   update  edit a row: name as printed, MRP, shelf life, packets, importer,
--           EAN, active
--
-- Printing stickers on a job card is unchanged: that reads job_cards view and
-- box_printing, which both roles already hold.
--
-- The planner also needs the section in its screen list (frontend
-- lib/modules.tsx, ROLE_MODULE_SCOPE); the production head is not scoped.
-- Needs 143 (the permission rows). Safe to run again.

INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  JOIN auth_permission p ON p.module = 'production'
                        AND p.sub_module = 'carton_labels'
                        AND p.sub_sub_module IS NULL
                        AND p.action IN ('view', 'create', 'update')
 WHERE r.role_name IN ('planner', 'production_head')
ON CONFLICT DO NOTHING;
