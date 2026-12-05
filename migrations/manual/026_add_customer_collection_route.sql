ALTER TABLE customer
    ADD COLUMN IF NOT EXISTS collection_route_id UUID
        REFERENCES collection_routes(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS ix_customer_collection_route_id
    ON customer (collection_route_id);
