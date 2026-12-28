BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION public.enterprise_package_valid(q integer, price bigint)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT (q, price) IN (
        (25, 37475), (100, 129900), (250, 299750), (500, 499500),
        (1000, 750000), (2000, 1199900), (5000, 2499900), (10000, 3999900)
    );
$$;

ALTER TABLE public.enterprise_orders
    DROP CONSTRAINT enterprise_iyzico_sandbox_orders_package_check,
    ADD CONSTRAINT enterprise_orders_package_check CHECK (
        (NOT package_checkout AND quantity BETWEEN 1 AND 25)
        OR (package_checkout AND currency = 'TRY' AND public.enterprise_package_valid(quantity, amount_minor))
    );

ALTER TABLE public.enterprise_usage_purchases
    DROP CONSTRAINT enterprise_usage_purchases_package_check,
    ADD CONSTRAINT enterprise_usage_purchases_package_check CHECK (
        (period_starts_at IS NOT NULL AND quantity BETWEEN 1 AND 25)
        OR (period_starts_at IS NULL AND bonus_quantity = 0 AND currency = 'TRY'
            AND public.enterprise_package_valid(quantity, amount_minor))
    );

-- Preserve the deployed account checks and payment verification logic.
DO $update$
DECLARE
    definition text := pg_get_functiondef(
        'public.record_enterprise_usage_purchase(uuid,text,integer,bigint,text,uuid)'::regprocedure);
    old_check constant text := '(paid_quantity, verified_amount_minor) NOT IN (
            (25, 37475), (100, 129900), (250, 299750), (500, 499500)
        )';
BEGIN
    IF position(old_check IN definition) = 0 THEN
        RAISE EXCEPTION 'Unexpected package validation in purchase function';
    END IF;
    EXECUTE replace(definition, old_check,
        'NOT public.enterprise_package_valid(paid_quantity, verified_amount_minor)');
END;
$update$;
COMMIT;
