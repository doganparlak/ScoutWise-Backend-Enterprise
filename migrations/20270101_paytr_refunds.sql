BEGIN;
SET LOCAL lock_timeout = '3s';
CREATE TABLE public.enterprise_paytr_refunds (
  reference_no varchar(32) PRIMARY KEY CHECK (reference_no ~ '^[0-9a-f]{32}$'),
  order_id uuid NOT NULL REFERENCES public.enterprise_orders(id),
  admin_id uuid NOT NULL,
  amount_minor bigint NOT NULL CHECK (amount_minor > 0),
  previous_minor bigint NOT NULL CHECK (previous_minor >= 0),
  revoke_count integer NOT NULL CHECK (revoke_count >= 0),
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','review','rejected','confirmed')),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.enterprise_paytr_refunds ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.enterprise_paytr_refunds FROM PUBLIC, anon, authenticated;
CREATE UNIQUE INDEX enterprise_paytr_one_open ON public.enterprise_paytr_refunds(order_id)
 WHERE state IN ('pending','review');
CREATE INDEX enterprise_paytr_history ON public.enterprise_paytr_refunds(order_id,created_at DESC);
COMMIT;
