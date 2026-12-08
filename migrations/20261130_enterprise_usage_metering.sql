BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_usage_events
    ADD COLUMN IF NOT EXISTS reserved_until TIMESTAMPTZ;

COMMIT;
