ALTER TABLE authentication_settings
    ADD COLUMN IF NOT EXISTS sms_otp_provider VARCHAR(20) NOT NULL DEFAULT 'pahappa'
    CONSTRAINT ck_authentication_settings_sms_otp_provider
    CHECK (sms_otp_provider IN ('pahappa', 'africas_talking'));
