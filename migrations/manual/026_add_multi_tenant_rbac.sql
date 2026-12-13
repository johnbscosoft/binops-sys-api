-- Multi-tenant RBAC with granular permissions and company/area/route scopes.
-- Idempotent: safe to run more than once.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

ALTER TABLE roles ALTER COLUMN company_id DROP NOT NULL;
ALTER TABLE roles ADD COLUMN IF NOT EXISTS is_system BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE roles ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'Active';
ALTER TABLE roles ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE UNIQUE INDEX IF NOT EXISTS uq_roles_company_name
    ON roles (company_id, LOWER(name))
    WHERE company_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS permissions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code VARCHAR(120) NOT NULL UNIQUE,
    module VARCHAR(80) NOT NULL,
    name VARCHAR(120) NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE permissions ALTER COLUMN id SET DEFAULT gen_random_uuid();
CREATE INDEX IF NOT EXISTS ix_permissions_code ON permissions (code);
CREATE INDEX IF NOT EXISTS ix_permissions_module ON permissions (module);

CREATE TABLE IF NOT EXISTS role_permissions (
    role_id UUID NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    permission_id UUID NOT NULL REFERENCES permissions(id) ON DELETE RESTRICT,
    PRIMARY KEY (role_id, permission_id)
);

CREATE TABLE IF NOT EXISTS user_role_assignments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id UUID NOT NULL REFERENCES roles(id) ON DELETE RESTRICT,
    company_id UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    scope_type VARCHAR(20) NOT NULL DEFAULT 'COMPANY',
    scope_id UUID,
    assigned_by UUID REFERENCES users(id) ON DELETE SET NULL,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_user_role_scope_type CHECK (scope_type IN ('COMPANY', 'AREA', 'ROUTE')),
    CONSTRAINT ck_user_role_scope_id CHECK (
        (scope_type = 'COMPANY' AND scope_id IS NULL)
        OR (scope_type IN ('AREA', 'ROUTE') AND scope_id IS NOT NULL)
    )
);
ALTER TABLE user_role_assignments ALTER COLUMN id SET DEFAULT gen_random_uuid();
CREATE INDEX IF NOT EXISTS ix_user_role_assignments_user ON user_role_assignments (user_id);
CREATE INDEX IF NOT EXISTS ix_user_role_assignments_role ON user_role_assignments (role_id);
CREATE INDEX IF NOT EXISTS ix_user_role_assignments_company ON user_role_assignments (company_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_role_assignment_scope
    ON user_role_assignments (
        user_id,
        role_id,
        company_id,
        scope_type,
        COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid)
    );

CREATE TABLE IF NOT EXISTS authorization_audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    actor_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    action VARCHAR(80) NOT NULL,
    target_type VARCHAR(40) NOT NULL,
    target_id UUID,
    details TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE authorization_audit_logs ALTER COLUMN id SET DEFAULT gen_random_uuid();
CREATE INDEX IF NOT EXISTS ix_authorization_audit_company ON authorization_audit_logs (company_id);
CREATE INDEX IF NOT EXISTS ix_authorization_audit_action ON authorization_audit_logs (action);

INSERT INTO permissions (code, module, name, description) VALUES
('customer.view', 'Customer management', 'View customers', 'View company customers'),
('customer.create', 'Customer management', 'Create customers', 'Create company customers'),
('customer.edit', 'Customer management', 'Edit customers', 'Update company customers'),
('customer.delete', 'Customer management', 'Delete customers', 'Delete company customers'),
('property.view', 'Properties', 'View properties', 'View properties and units'),
('property.create', 'Properties', 'Create properties', 'Create properties and units'),
('property.edit', 'Properties', 'Edit properties', 'Update properties and units'),
('property.delete', 'Properties', 'Delete properties', 'Delete properties and units'),
('subscription.view', 'Subscriptions', 'View subscriptions', 'View subscription plans and contracts'),
('subscription.create', 'Subscriptions', 'Create subscriptions', 'Create subscription plans and contracts'),
('subscription.edit', 'Subscriptions', 'Edit subscriptions', 'Update subscription plans and contracts'),
('subscription.delete', 'Subscriptions', 'Delete subscriptions', 'Delete subscription plans and contracts'),
('schedule.view', 'Schedules', 'View schedules', 'View collection schedules'),
('schedule.create', 'Schedules', 'Create schedules', 'Create collection schedules'),
('schedule.edit', 'Schedules', 'Edit schedules', 'Update collection schedules'),
('schedule.delete', 'Schedules', 'Delete schedules', 'Delete collection schedules'),
('daily_job.view', 'Daily operations', 'View daily jobs', 'View daily jobs'),
('daily_job.generate', 'Daily operations', 'Generate daily jobs', 'Generate jobs from schedules'),
('daily_job.assign', 'Daily operations', 'Assign daily jobs', 'Assign vehicles, routes and collectors'),
('daily_job.edit', 'Daily operations', 'Edit daily jobs', 'Update daily jobs'),
('pickup.view', 'Daily operations', 'View pickups', 'View permitted pickups'),
('pickup.complete', 'Daily operations', 'Complete pickups', 'Mark a pickup collected'),
('pickup.mark_missed', 'Daily operations', 'Mark missed pickups', 'Mark a pickup missed'),
('invoice.view', 'Finance', 'View invoices', 'View invoices'),
('invoice.create', 'Finance', 'Create invoices', 'Create invoices'),
('invoice.edit', 'Finance', 'Edit invoices', 'Update invoices'),
('invoice.send', 'Finance', 'Send invoices', 'Send invoices and receipts'),
('payment.view', 'Finance', 'View payments', 'View payments'),
('payment.record', 'Finance', 'Record payments', 'Record customer payments'),
('dashboard.operations', 'Dashboards and reports', 'Operations dashboard', 'View the operations dashboard'),
('report.operations', 'Dashboards and reports', 'Operations reports', 'View operations reports'),
('report.finance', 'Dashboards and reports', 'Financial reports', 'View financial reports'),
('report.export', 'Dashboards and reports', 'Export reports', 'Export permitted reports'),
('user.view', 'Administration', 'View users', 'View company users'),
('user.manage', 'Administration', 'Manage users', 'Create, edit and deactivate company users'),
('role.view', 'Administration', 'View roles', 'View company roles and permissions'),
('role.manage', 'Administration', 'Manage roles', 'Create and edit company roles'),
('settings.view', 'Administration', 'View settings', 'View company settings'),
('settings.manage', 'Administration', 'Manage settings', 'Update company settings'),
('collection.view', 'Collection setup', 'View collection setup', 'View areas and routes'),
('collection.manage', 'Collection setup', 'Manage collection setup', 'Create and edit areas and routes'),
('vehicle.view', 'Fleet', 'View vehicles', 'View company vehicles'),
('vehicle.manage', 'Fleet', 'Manage vehicles', 'Create and edit company vehicles'),
('staff.view', 'Human resource', 'View staff', 'View company staff'),
('staff.manage', 'Human resource', 'Manage staff', 'Create and edit company staff')
ON CONFLICT (code) DO UPDATE SET
    module = EXCLUDED.module,
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    updated_at = NOW();

INSERT INTO roles (id, company_id, name, description, is_system, status)
SELECT gen_random_uuid(), c.id, template.name, template.description, TRUE, 'Active'
FROM companies c
CROSS JOIN (VALUES
    ('Administrator', 'Full access to all company functions'),
    ('Operations Manager', 'Manages customers, properties, schedules and daily operations'),
    ('Dispatcher', 'Plans schedules and dispatches daily work'),
    ('Collector', 'Works assigned pickups and records collections'),
    ('Finance Officer', 'Manages invoices, payments and financial reports'),
    ('Viewer', 'Read-only access to operational modules')
) AS template(name, description)
WHERE NOT EXISTS (
    SELECT 1 FROM roles r
    WHERE r.company_id = c.id AND LOWER(r.name) = LOWER(template.name)
);

-- Administrator receives every permission.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r CROSS JOIN permissions p
WHERE r.name = 'Administrator' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Operations Manager.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r JOIN permissions p ON
    p.code LIKE 'customer.%' OR p.code LIKE 'property.%'
    OR p.code IN ('subscription.view', 'schedule.view', 'schedule.create', 'schedule.edit',
                  'schedule.delete', 'daily_job.view', 'daily_job.generate', 'daily_job.assign',
                  'daily_job.edit', 'pickup.view', 'pickup.complete', 'pickup.mark_missed',
                  'dashboard.operations', 'report.operations', 'report.export',
                  'collection.view', 'collection.manage', 'vehicle.view', 'staff.view')
WHERE r.name = 'Operations Manager' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Dispatcher.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r JOIN permissions p ON p.code IN (
    'customer.view', 'property.view', 'subscription.view',
    'schedule.view', 'schedule.create', 'schedule.edit', 'schedule.delete',
    'daily_job.view', 'daily_job.generate', 'daily_job.assign', 'daily_job.edit',
    'pickup.view', 'dashboard.operations', 'collection.view', 'vehicle.view', 'staff.view'
)
WHERE r.name = 'Dispatcher' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Collector.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r JOIN permissions p ON p.code IN (
    'daily_job.view', 'pickup.view', 'pickup.complete', 'pickup.mark_missed', 'payment.record'
)
WHERE r.name = 'Collector' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Finance Officer.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r JOIN permissions p ON
    p.code = 'customer.view' OR p.code LIKE 'invoice.%' OR p.code LIKE 'payment.%'
    OR p.code IN ('report.finance', 'report.export')
WHERE r.name = 'Finance Officer' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Viewer gets non-mutating access.
INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id FROM roles r JOIN permissions p ON
    p.code LIKE '%.view' OR p.code IN ('dashboard.operations', 'report.operations', 'report.finance')
WHERE r.name = 'Viewer' AND r.company_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Preserve legacy assignments as company-scoped assignments.
INSERT INTO user_role_assignments (user_id, role_id, company_id, scope_type, scope_id)
SELECT ur.user_id, ur.role_id, u.company_id, 'COMPANY', NULL
FROM user_roles ur
JOIN users u ON u.id = ur.user_id
JOIN roles r ON r.id = ur.role_id AND r.company_id = u.company_id
ON CONFLICT DO NOTHING;

-- Ensure every legacy superuser keeps full access.
INSERT INTO user_role_assignments (user_id, role_id, company_id, scope_type, scope_id)
SELECT u.id, r.id, u.company_id, 'COMPANY', NULL
FROM users u
JOIN roles r ON r.company_id = u.company_id AND r.name = 'Administrator'
WHERE u.is_superuser = TRUE AND u.deleted_at IS NULL
ON CONFLICT DO NOTHING;
