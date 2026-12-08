BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.enterprise_iyzico_sandbox_orders (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
    checkout_token TEXT NOT NULL UNIQUE,
    payment_id TEXT UNIQUE,
    country TEXT NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    currency TEXT NOT NULL CHECK (currency IN ('TRY', 'USD')),
    amount_minor BIGINT NOT NULL CHECK (amount_minor > 0),
    quantity SMALLINT NOT NULL CHECK (quantity BETWEEN 1 AND 25),
    locale TEXT NOT NULL CHECK (locale IN ('tr', 'en')),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'success', 'failure')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ
);

ALTER TABLE public.enterprise_iyzico_sandbox_orders ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.enterprise_iyzico_sandbox_orders FROM PUBLIC;

COMMIT;
