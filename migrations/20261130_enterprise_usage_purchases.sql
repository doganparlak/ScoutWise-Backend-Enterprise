BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.enterprise_usage_purchases (
    payment_id TEXT PRIMARY KEY CHECK (length(payment_id) BETWEEN 1 AND 128),
    user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
    grant_id BIGINT NOT NULL UNIQUE,
    quantity SMALLINT NOT NULL CHECK (quantity BETWEEN 1 AND 25),
    bonus_quantity SMALLINT NOT NULL CHECK (bonus_quantity BETWEEN 0 AND 4),
    amount_minor BIGINT NOT NULL CHECK (amount_minor > 0),
    currency TEXT NOT NULL CHECK (currency IN ('TRY', 'USD')),
    period_starts_at TIMESTAMPTZ NOT NULL,
    paid_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (user_id, grant_id)
        REFERENCES public.enterprise_usage_grants(user_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS enterprise_usage_purchases_by_period
    ON public.enterprise_usage_purchases (user_id, period_starts_at DESC);

ALTER TABLE public.enterprise_usage_purchases ENABLE ROW LEVEL SECURITY;

-- Internal entry point for a payment that the backend has verified with iyzico.
-- Payment, period and grant are recorded in the caller's transaction.
CREATE OR REPLACE FUNCTION public.record_enterprise_usage_purchase(
    account_id UUID, verified_payment_id TEXT, paid_quantity INTEGER,
    verified_amount_minor BIGINT, verified_currency TEXT
)
RETURNS public.enterprise_usage_purchases
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    purchase public.enterprise_usage_purchases;
    account_email TEXT;
    approved_at TIMESTAMPTZ;
    period_start TIMESTAMPTZ;
    already_paid INTEGER;
    bonus INTEGER;
    new_grant BIGINT;
BEGIN
    SELECT email INTO account_email FROM public.enterprise_users
    WHERE id = account_id AND is_email_verified FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Verified Enterprise account required' USING ERRCODE = '22023';
    END IF;

    SELECT * INTO purchase FROM public.enterprise_usage_purchases WHERE payment_id = verified_payment_id;
    IF FOUND THEN
        IF purchase.user_id IS DISTINCT FROM account_id
            OR purchase.quantity IS DISTINCT FROM paid_quantity
            OR purchase.amount_minor IS DISTINCT FROM verified_amount_minor
            OR purchase.currency IS DISTINCT FROM verified_currency THEN
            RAISE EXCEPTION 'Payment details do not match the recorded purchase' USING ERRCODE = '22023';
        END IF;
        RETURN purchase;
    END IF;

    IF paid_quantity IS NULL OR paid_quantity NOT BETWEEN 1 AND 25 OR
        verified_payment_id IS NULL OR length(verified_payment_id) NOT BETWEEN 1 AND 128 OR
        verified_amount_minor IS NULL OR verified_amount_minor <= 0 OR
        verified_currency IS NULL OR verified_currency NOT IN ('TRY', 'USD') THEN
        RAISE EXCEPTION 'Invalid Enterprise purchase' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.enterprise_auth_allowlist
        WHERE is_active AND lower(email) = lower(account_email)
    ) THEN
        RAISE EXCEPTION 'Agreement accounts do not buy analysis rights' USING ERRCODE = '22023';
    END IF;

    approved_at := clock_timestamp();
    SELECT max(period_starts_at), COALESCE(sum(quantity), 0)
        INTO period_start, already_paid
    FROM public.enterprise_usage_purchases
    WHERE user_id = account_id AND period_starts_at + INTERVAL '720 hours' > approved_at;
    period_start := COALESCE(period_start, approved_at);

    IF already_paid + paid_quantity > 25 THEN
        RAISE EXCEPTION 'Enterprise purchase limit exceeded' USING ERRCODE = '22023';
    END IF;
    bonus := LEAST(4, (already_paid + paid_quantity) / 5) - LEAST(4, already_paid / 5);

    INSERT INTO public.enterprise_usage_grants (user_id, source, quantity, expires_at, created_at)
    VALUES (account_id, 'purchase', paid_quantity + bonus, approved_at + INTERVAL '720 hours', approved_at)
    RETURNING id INTO new_grant;

    INSERT INTO public.enterprise_usage_purchases (
        payment_id, user_id, grant_id, quantity, bonus_quantity, amount_minor, currency, period_starts_at, paid_at
    )
    VALUES (
        verified_payment_id, account_id, new_grant, paid_quantity, bonus,
        verified_amount_minor, verified_currency, period_start, approved_at
    )
    RETURNING * INTO purchase;
    RETURN purchase;
END;
$$;

REVOKE ALL ON FUNCTION public.record_enterprise_usage_purchase(UUID, TEXT, INTEGER, BIGINT, TEXT) FROM PUBLIC;
DO $$
DECLARE
    role_name TEXT;
BEGIN
    FOR role_name IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated') LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION public.record_enterprise_usage_purchase(UUID, TEXT, INTEGER, BIGINT, TEXT) FROM %I', role_name);
    END LOOP;
END;
$$;

COMMIT;
