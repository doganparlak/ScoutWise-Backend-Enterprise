BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_iyzico_sandbox_orders
    ADD COLUMN package_checkout BOOLEAN NOT NULL DEFAULT FALSE,
    DROP CONSTRAINT enterprise_iyzico_sandbox_orders_quantity_check,
    DROP CONSTRAINT enterprise_iyzico_sandbox_orders_credited_uses_check,
    DROP CONSTRAINT enterprise_iyzico_sandbox_orders_revoked_uses_check,
    ADD CONSTRAINT enterprise_iyzico_sandbox_orders_package_check CHECK (
        (NOT package_checkout AND quantity BETWEEN 1 AND 25)
        OR (package_checkout AND currency = 'TRY' AND (quantity, amount_minor) IN (
            (25, 37475), (100, 129900), (250, 299750), (500, 499500)
        ))
    ),
    ADD CONSTRAINT enterprise_iyzico_sandbox_orders_credited_uses_check CHECK (
        credited_uses BETWEEN 1 AND quantity + CASE WHEN package_checkout THEN 0 ELSE 4 END
    ),
    ADD CONSTRAINT enterprise_iyzico_sandbox_orders_revoked_uses_check CHECK (
        revoked_uses BETWEEN 0 AND quantity + CASE WHEN package_checkout THEN 0 ELSE 4 END
    );

ALTER TABLE public.enterprise_usage_purchases
    ALTER COLUMN period_starts_at DROP NOT NULL,
    DROP CONSTRAINT enterprise_usage_purchases_quantity_check,
    ADD CONSTRAINT enterprise_usage_purchases_package_check CHECK (
        (period_starts_at IS NOT NULL AND quantity BETWEEN 1 AND 25)
        OR (period_starts_at IS NULL AND bonus_quantity = 0 AND currency = 'TRY'
            AND (quantity, amount_minor) IN ((25, 37475), (100, 129900), (250, 299750), (500, 499500)))
    );

CREATE OR REPLACE FUNCTION public.record_enterprise_usage_purchase(
    account_id UUID, verified_payment_id TEXT, paid_quantity INTEGER,
    verified_amount_minor BIGINT, verified_currency TEXT, opened_sandbox_order_id UUID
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
    bonus INTEGER := 0;
    new_grant BIGINT;
    is_package BOOLEAN := TRUE;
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

    IF paid_quantity IS NULL OR verified_payment_id IS NULL
        OR length(verified_payment_id) NOT BETWEEN 1 AND 128
        OR verified_amount_minor IS NULL OR verified_amount_minor <= 0
        OR verified_currency IS NULL OR verified_currency NOT IN ('TRY', 'USD') THEN
        RAISE EXCEPTION 'Invalid Enterprise purchase' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.enterprise_auth_allowlist
        WHERE is_active AND lower(email) = lower(account_email)
    ) THEN
        RAISE EXCEPTION 'Agreement accounts do not buy analysis rights' USING ERRCODE = '22023';
    END IF;

    IF opened_sandbox_order_id IS NOT NULL THEN
        SELECT checkout.package_checkout INTO is_package
        FROM public.enterprise_iyzico_sandbox_orders AS checkout
        WHERE checkout.id = opened_sandbox_order_id
          AND checkout.state = 'success'
          AND checkout.user_id = account_id
          AND 'iyzico-sandbox:' || checkout.payment_id = verified_payment_id
          AND checkout.quantity = paid_quantity
          AND checkout.amount_minor = verified_amount_minor
          AND checkout.currency = verified_currency;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Verified Enterprise checkout required' USING ERRCODE = '22023';
        END IF;
    END IF;

    approved_at := clock_timestamp();
    IF is_package THEN
        IF verified_currency <> 'TRY' OR (paid_quantity, verified_amount_minor) NOT IN (
            (25, 37475), (100, 129900), (250, 299750), (500, 499500)
        ) THEN
            RAISE EXCEPTION 'Invalid Enterprise package price or quantity' USING ERRCODE = '22023';
        END IF;
    ELSE
        -- Checkouts opened before packages retain their original bonus terms.
        SELECT max(period_starts_at), COALESCE(sum(quantity), 0)
            INTO period_start, already_paid
        FROM public.enterprise_usage_purchases
        WHERE user_id = account_id AND period_starts_at + INTERVAL '720 hours' > approved_at;
        period_start := COALESCE(period_start, approved_at);
        bonus := LEAST(4, (already_paid + paid_quantity) / 5) - LEAST(4, already_paid / 5);
    END IF;

    INSERT INTO public.enterprise_usage_grants (user_id, source, quantity, created_at)
    VALUES (account_id, 'purchase', paid_quantity + bonus, approved_at)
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

COMMIT;
