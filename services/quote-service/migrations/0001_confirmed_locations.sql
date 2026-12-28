-- Apply to an existing Quote Service database before deploying the L6 code.
BEGIN;
ALTER TABLE quote_sessions
    ADD COLUMN IF NOT EXISTS source_locations_key VARCHAR(80);
CREATE UNIQUE INDEX IF NOT EXISTS uq_quote_sessions_source_locations_key
    ON quote_sessions (source_locations_key);
ALTER TABLE quote_sessions
    ALTER COLUMN pickup_lat TYPE DOUBLE PRECISION,
    ALTER COLUMN pickup_lng TYPE DOUBLE PRECISION,
    ALTER COLUMN dropoff_lat TYPE DOUBLE PRECISION,
    ALTER COLUMN dropoff_lng TYPE DOUBLE PRECISION;
COMMIT;
