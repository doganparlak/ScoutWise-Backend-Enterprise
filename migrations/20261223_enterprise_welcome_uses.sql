BEGIN;
SET LOCAL lock_timeout = '5s';

-- NULL preserves the standard five uses for individual accounts.
ALTER TABLE public.enterprise_auth_allowlist
    ADD COLUMN IF NOT EXISTS welcome_uses integer
    CHECK (welcome_uses IS NULL OR (access_type = 'individual' AND welcome_uses > 0));

COMMIT;
