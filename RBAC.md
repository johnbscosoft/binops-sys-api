# WasteOps role-based access control

WasteOps uses company-isolated roles with granular `resource.action` permissions.
Users can hold multiple assignments and each assignment applies to the entire
company, one collection area, or one collection route.

## Data model

- `permissions`: stable permission catalogue.
- `roles`: company roles. Built-in roles are protected from deletion.
- `role_permissions`: permissions included in each role.
- `user_role_assignments`: user, role and scope assignments.
- `authorization_audit_logs`: role and assignment changes.
- `user_roles`: retained as a legacy compatibility table; new access decisions
  use `user_role_assignments`.

Migration `migrations/manual/026_add_multi_tenant_rbac.sql` seeds six roles for
every company, preserves legacy assignments, and assigns existing superusers to
Administrator.

## Default roles

- **Administrator**: every permission in the company.
- **Operations Manager**: customer, property, schedule and daily operations.
- **Dispatcher**: schedules, job generation and dispatch visibility.
- **Collector**: assigned pickup viewing, completion, missed status and payment.
- **Finance Officer**: invoices, payments and financial reporting.
- **Viewer**: read-only permissions.

## Scopes

- `COMPANY`: permission applies to the whole company.
- `AREA`: permission applies to jobs and pickups under one area.
- `ROUTE`: permission applies to jobs and pickups under one route.

Collectors should normally receive AREA or ROUTE assignments. Daily-job and
pickup queries enforce these scopes on the server, as do the customer and
schedule operations that use area or route assignments. Permissions for
company-wide resources such as user administration, settings and invoice
management require a COMPANY assignment.

## Administration workflow

1. Open **Administration → Roles & Permissions**.
2. Create or select a role and choose permissions by module.
3. Open **User assignments**, select the user and role, then choose Company,
   Area, or Route scope.
4. Save the assignment. New requests use the updated permissions immediately;
   the web and mobile clients refresh `/users/me` to update navigation.

The API remains authoritative. Hidden UI controls do not replace the FastAPI
permission dependencies and company filters.
