BEGIN;
SET LOCAL lock_timeout = '3s';
-- The old alias must never be dropped if it is a physical table.
DROP VIEW IF EXISTS public.enterprise_iyzico_sandbox_orders RESTRICT;

ALTER TABLE public.enterprise_orders
  ADD COLUMN buyer_first_name text,
  ADD COLUMN buyer_last_name text,
  ADD COLUMN buyer_email varchar(100),
  ADD COLUMN buyer_phone varchar(20),
  ADD COLUMN billing_type text,
  ADD COLUMN billing_address varchar(400),
  ADD COLUMN billing_city varchar(400),
  ADD COLUMN billing_postal_code varchar(400),
  ADD COLUMN billing_company_name varchar(200),
  ADD COLUMN billing_tax_office varchar(100),
  ADD COLUMN billing_tax_id varchar(50),
  ADD CONSTRAINT enterprise_order_billing_valid CHECK ((
    -- Legacy orders have no billing snapshot.
    num_nonnulls(buyer_first_name,buyer_last_name,buyer_email,buyer_phone,billing_type,
      billing_address,billing_city,billing_postal_code,billing_company_name,billing_tax_office,billing_tax_id) = 0
    OR (
      country IS NOT NULL AND btrim(country) <> ''
      AND btrim(buyer_first_name) <> '' AND btrim(buyer_last_name) <> ''
      AND length(buyer_first_name || ' ' || buyer_last_name) <= 60
      AND btrim(buyer_email) <> '' AND btrim(buyer_phone) <> ''
      AND btrim(billing_address) <> '' AND btrim(billing_city) <> ''
      AND length(concat_ws(', ', billing_address,billing_city,nullif(billing_postal_code,''))) <= 400
      AND (
        (billing_type = 'individual' AND billing_company_name IS NULL
          AND billing_tax_office IS NULL AND billing_tax_id IS NULL)
        OR (billing_type = 'business' AND btrim(billing_company_name) <> ''
          AND CASE WHEN country = 'TR' THEN
            btrim(billing_tax_office) <> '' AND billing_tax_id ~ '^[0-9]{10,11}$'
          ELSE billing_tax_office IS NULL END)
      )
    )
  ) IS TRUE);
COMMIT;
