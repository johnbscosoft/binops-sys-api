BEGIN;

INSERT INTO permissions (code, module, name, description) VALUES
    ('notification.view', 'Notifications', 'View notifications', 'Open the Notifications page'),
    ('notification.send', 'Notifications', 'Send notifications', 'Send SMS notifications and check the SMS balance')
ON CONFLICT (code) DO NOTHING;

INSERT INTO role_permissions (role_id, permission_id)
SELECT roles.id, permissions.id
FROM roles
CROSS JOIN permissions
WHERE roles.is_system
  AND roles.company_id IS NOT NULL
  AND LOWER(roles.name) = 'administrator'
  AND permissions.code IN ('notification.view', 'notification.send')
ON CONFLICT DO NOTHING;

COMMIT;
