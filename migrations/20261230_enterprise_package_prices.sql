-- This constraint validates stored orders as well as new purchases.
-- Checkout separately enforces only the six active prices.
CREATE OR REPLACE FUNCTION public.enterprise_package_valid(q integer, price bigint)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT (q, price) IN (
        (25, 29999), (100, 99999), (250, 229999), (500, 379999),
        (1000, 599999), (2000, 939999),
        -- Preserve earlier orders, payment callbacks and refunds.
        (25, 37475), (100, 129900), (250, 299750), (500, 499500),
        (1000, 750000), (2000, 1199900), (5000, 2499900), (10000, 3999900)
    );
$$;
