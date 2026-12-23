-- 163_customer_returns_store_head.sql — store heads work Customer Returns.
--
-- 133 added the customer_returns permission catalog and granted it to no role, so
-- only admins could raise or change a return. The store team of a warehouse is
-- who receives a return, so store_head gets the four permissions together (the
-- New screen needs all of them: see app/modules/customer_returns/permissions.py):
--
--   returns.create   raise a return and send it for approval
--   returns.edit     change its header or lines (while undecided)
--   returns.delete   delete it (while undecided)
--   boxes.edit       print, save or remove its boxes
--
-- Each store head stays inside their own warehouses: cr_permission checks the
-- return's factory unit against auth_user.allowed_warehouses, and the list and
-- the export show a warehouse-locked user those units only.
--
-- Not granted: deciding a return (approve / reject / hold), which stays with its
-- Business Head and the deputy approvers.
-- Safe to run again.

INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  JOIN auth_permission p ON p.module = 'customer_returns'
                        AND p.sub_sub_module IS NULL
                        AND (p.sub_module, p.action) IN (('returns', 'create'),
                                                         ('returns', 'edit'),
                                                         ('returns', 'delete'),
                                                         ('boxes', 'edit'))
 WHERE r.role_name = 'store_head'
ON CONFLICT DO NOTHING;
