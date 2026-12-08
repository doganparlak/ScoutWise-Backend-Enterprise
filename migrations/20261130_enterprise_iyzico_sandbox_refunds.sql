BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_iyzico_sandbox_orders
    ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS revoked_uses SMALLINT CHECK (revoked_uses BETWEEN 0 AND 29);

COMMIT;
