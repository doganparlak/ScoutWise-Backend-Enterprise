BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.enterprise_usage_grants (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('welcome', 'purchase')),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, id)
);

CREATE UNIQUE INDEX IF NOT EXISTS enterprise_usage_one_welcome_grant
    ON public.enterprise_usage_grants (user_id) WHERE source = 'welcome';

CREATE INDEX IF NOT EXISTS enterprise_usage_grants_by_expiry
    ON public.enterprise_usage_grants (user_id, expires_at, id);

CREATE TABLE IF NOT EXISTS public.enterprise_usage_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id UUID NOT NULL,
    grant_id BIGINT NOT NULL,
    action_type TEXT NOT NULL,
    action_key TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, action_type, action_key),
    FOREIGN KEY (user_id, grant_id)
        REFERENCES public.enterprise_usage_grants(user_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS enterprise_usage_events_by_grant
    ON public.enterprise_usage_events (user_id, grant_id);

ALTER TABLE public.enterprise_usage_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.enterprise_usage_events ENABLE ROW LEVEL SECURITY;

-- Wait for in-flight signups before backfilling. Subsequent verification
-- transactions will see the new ledger and issue the grant themselves.
LOCK TABLE public.enterprise_users IN SHARE ROW EXCLUSIVE MODE;

INSERT INTO public.enterprise_usage_grants (user_id, source, quantity)
SELECT account.id, 'welcome', 3
FROM public.enterprise_users AS account
WHERE account.is_email_verified
  AND NOT EXISTS (
      SELECT 1
      FROM public.enterprise_auth_allowlist AS permission
      WHERE lower(permission.email) = lower(account.email)
        AND permission.is_active
  )
ON CONFLICT (user_id) WHERE source = 'welcome' DO NOTHING;

COMMIT;
