BEGIN;

CREATE TABLE IF NOT EXISTS invoice_payments (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    invoice_id UUID NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    customer_id INTEGER NOT NULL REFERENCES customer(id),
    payment_method VARCHAR(20) NOT NULL,
    mobile_money_provider VARCHAR(20),
    transaction_reference VARCHAR(100),
    cash_denominations JSON NOT NULL DEFAULT '{}'::json,
    amount_received NUMERIC(14, 2) NOT NULL,
    amount_applied NUMERIC(14, 2) NOT NULL,
    change_given NUMERIC(14, 2) NOT NULL DEFAULT 0,
    currency VARCHAR(3) NOT NULL DEFAULT 'UGX',
    received_by VARCHAR(255),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_invoice_payments_transaction_reference UNIQUE (transaction_reference),
    CONSTRAINT ck_invoice_payments_method CHECK (payment_method IN ('CASH', 'MOBILE_MONEY')),
    CONSTRAINT ck_invoice_payments_amounts CHECK (amount_received >= 0 AND amount_applied >= 0 AND change_given >= 0),
    CONSTRAINT ck_invoice_payments_method_details CHECK (
        (payment_method = 'CASH' AND mobile_money_provider IS NULL AND transaction_reference IS NULL)
        OR
        (payment_method = 'MOBILE_MONEY' AND mobile_money_provider IN ('MTN', 'AIRTEL') AND transaction_reference IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_invoice_payments_company_id ON invoice_payments (company_id);
CREATE INDEX IF NOT EXISTS ix_invoice_payments_invoice_id ON invoice_payments (invoice_id);
CREATE INDEX IF NOT EXISTS ix_invoice_payments_customer_id ON invoice_payments (customer_id);

COMMIT;
