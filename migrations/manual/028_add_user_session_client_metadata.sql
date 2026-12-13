BEGIN;

ALTER TABLE user_sessions
    ADD COLUMN IF NOT EXISTS username VARCHAR,
    ADD COLUMN IF NOT EXISTS device_type VARCHAR(16),
    ADD COLUMN IF NOT EXISTS login_type VARCHAR(16);

ALTER TABLE two_factor_challenges
    ADD COLUMN IF NOT EXISTS device_type VARCHAR(16),
    ADD COLUMN IF NOT EXISTS login_type VARCHAR(16);

UPDATE user_sessions AS session
SET username = users.username
FROM users
WHERE session.user_id = users.id
  AND session.username IS NULL
  AND users.username IS NOT NULL;

COMMIT;
