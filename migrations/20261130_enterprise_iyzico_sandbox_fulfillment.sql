BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_iyzico_sandbox_orders
    ADD COLUMN IF NOT EXISTS credited_uses SMALLINT CHECK (credited_uses BETWEEN 1 AND 29);

COMMIT;
