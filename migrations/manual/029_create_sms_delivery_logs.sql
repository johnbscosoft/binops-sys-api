CREATE TABLE IF NOT EXISTS sms_delivery_logs (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    recipient_number VARCHAR(15) NOT NULL,
    message TEXT NOT NULL,
    attempted_at TIMESTAMPTZ NOT NULL,
    sent_at TIMESTAMPTZ,
    provider_response JSONB NOT NULL,
    status VARCHAR(8) NOT NULL,
    CONSTRAINT ck_sms_delivery_log_status CHECK (status IN ('sent', 'not_sent'))
);

CREATE INDEX IF NOT EXISTS ix_sms_delivery_logs_company_attempted_at
    ON sms_delivery_logs (company_id, attempted_at);
