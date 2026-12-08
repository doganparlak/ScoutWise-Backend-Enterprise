BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_iyzico_sandbox_orders
    ADD COLUMN IF NOT EXISTS refunded_amount_minor BIGINT
        CHECK (refunded_amount_minor > 0 AND refunded_amount_minor <= amount_minor);

COMMIT;
