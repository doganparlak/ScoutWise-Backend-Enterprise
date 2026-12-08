BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_usage_grants
    DROP CONSTRAINT IF EXISTS enterprise_usage_grants_quantity_check,
    ADD CONSTRAINT enterprise_usage_grants_quantity_check
        CHECK (quantity > 0 OR (source = 'purchase' AND quantity = 0));

COMMIT;
