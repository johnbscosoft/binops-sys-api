ALTER TABLE users ADD COLUMN IF NOT EXISTS staff_id UUID REFERENCES staff(id) ON DELETE SET NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_users_live_staff
    ON users (staff_id) WHERE staff_id IS NOT NULL AND deleted_at IS NULL;

-- Match existing users only when the company and both names agree and either
-- the phone number or the employee-generated username confirms the match.
WITH matches AS (
    SELECT u.id AS user_id, s.id AS staff_id,
           count(*) OVER (PARTITION BY u.id) AS staff_matches,
           count(*) OVER (PARTITION BY s.id) AS user_matches
    FROM users u
    JOIN staff s ON s.company_id = u.company_id
        AND lower(btrim(s.first_name)) = lower(btrim(u.first_name))
        AND lower(btrim(s.last_name)) = lower(btrim(u.last_name))
    WHERE u.deleted_at IS NULL AND u.staff_id IS NULL
      AND btrim(s.first_name) <> '' AND btrim(s.last_name) <> ''
      AND NOT EXISTS (
          SELECT 1 FROM users linked WHERE linked.staff_id = s.id AND linked.deleted_at IS NULL
      )
      AND (
          lower(btrim(u.username)) = regexp_replace(
              lower(btrim(s.first_name) || '.' || btrim(s.last_name)), '[[:space:]]+', '.', 'g'
          )
          OR (
              nullif(btrim(u.phone_number), '') IS NOT NULL
              AND regexp_replace(regexp_replace(u.phone_number, '[^0-9]', '', 'g'),
                  '^(00256|256|0)([0-9]{9})$', '\2')
              = regexp_replace(s.phone_number, '^(256|0)([0-9]{9})$', '\2')
          )
      )
)
UPDATE users u SET staff_id = m.staff_id
FROM matches m
WHERE u.id = m.user_id AND m.staff_matches = 1 AND m.user_matches = 1;
