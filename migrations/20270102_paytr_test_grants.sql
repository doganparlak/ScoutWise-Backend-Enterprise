BEGIN;
SET LOCAL lock_timeout='3s';
ALTER TABLE public.enterprise_orders ADD COLUMN test_grant_id bigint UNIQUE,
 ADD FOREIGN KEY (user_id,test_grant_id) REFERENCES public.enterprise_usage_grants(user_id,id),
 ADD CHECK (test_grant_id IS NULL OR (payment_provider='paytr-test' AND state='success' AND verified_at IS NOT NULL));
COMMIT;
