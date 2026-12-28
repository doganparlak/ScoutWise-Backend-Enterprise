BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE public.enterprise_orders
  ADD COLUMN payment_provider text NOT NULL DEFAULT 'iyzico-sandbox',
  ADD COLUMN merchant_oid varchar(64) UNIQUE,
  ADD COLUMN provider_total_minor bigint,
  ADD COLUMN failure_code varchar(64),
  ALTER COLUMN checkout_token DROP NOT NULL,
  ADD CONSTRAINT enterprise_provider_shape CHECK ((
    (payment_provider = 'iyzico-sandbox' AND checkout_token IS NOT NULL AND merchant_oid IS NULL)
    OR (payment_provider IN ('paytr','paytr-test') AND checkout_token IS NULL
      AND merchant_oid ~ '^[A-Za-z0-9]{1,64}$' AND package_checkout AND currency='TRY'
      AND billing_type IS NOT NULL
      AND (failure_code IS NULL OR state='failure')
      AND (provider_total_minor IS NULL OR provider_total_minor > 0)
      AND CASE WHEN state='success' THEN
        verified_at IS NOT NULL AND payment_id=merchant_oid AND provider_total_minor >= amount_minor
      ELSE payment_id IS NULL AND credited_uses IS NULL END
      AND (payment_provider <> 'paytr-test' OR credited_uses IS NULL))
  ) IS TRUE),
  ADD UNIQUE (user_id,id);

ALTER TABLE public.enterprise_usage_purchases
  ADD COLUMN order_id uuid UNIQUE,
  ADD FOREIGN KEY (user_id,order_id) REFERENCES public.enterprise_orders(user_id,id),
  ADD CONSTRAINT enterprise_paytr_order_required CHECK (
    payment_id NOT LIKE 'paytr-test:%' AND (payment_id NOT LIKE 'paytr:%' OR order_id IS NOT NULL)
  );
UPDATE public.enterprise_usage_purchases p SET order_id=o.id
FROM public.enterprise_orders o
WHERE p.user_id=o.user_id AND p.payment_id=o.payment_provider||':'||o.payment_id;

-- Preserve the deployed function signature, account lock and package rules.
DO $migration$
DECLARE
  original text := pg_get_functiondef('public.record_enterprise_usage_purchase(uuid,text,integer,bigint,text,uuid)'::regprocedure);
  revised text;
BEGIN
  revised := replace(original, $old$AND 'iyzico-sandbox:' || checkout.payment_id = verified_payment_id$old$,
    $new$AND checkout.payment_provider IN ('iyzico-sandbox','paytr')
          AND checkout.refunded_at IS NULL
          AND checkout.payment_provider || ':' || checkout.payment_id = verified_payment_id$new$);
  IF revised=original OR position('period_starts_at, paid_at' in revised)=0
     OR position('period_start, approved_at' in revised)=0
     OR position('IF purchase.user_id' in revised)=0 THEN
    RAISE EXCEPTION 'Unexpected purchase function';
  END IF;
  revised := replace(revised,'IF purchase.user_id','IF (opened_sandbox_order_id IS NOT NULL AND purchase.order_id IS DISTINCT FROM opened_sandbox_order_id) OR purchase.user_id');
  revised := replace(revised,'period_starts_at, paid_at','period_starts_at, paid_at, order_id');
  revised := replace(revised,'period_start, approved_at','period_start, approved_at, opened_sandbox_order_id');
  EXECUTE revised;
END;
$migration$;
COMMIT;
