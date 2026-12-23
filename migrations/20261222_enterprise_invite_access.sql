BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.enterprise_auth_allowlist
    ADD COLUMN IF NOT EXISTS access_type TEXT NOT NULL DEFAULT 'agreement'
    CHECK (access_type IN ('agreement', 'individual'));

-- Reject ambiguous legacy addresses rather than silently merging permissions.
CREATE UNIQUE INDEX IF NOT EXISTS enterprise_invite_email_unique
    ON public.enterprise_auth_allowlist (lower(email));

-- Keep the installed checkout implementation and privileges intact.
DO $migration$
DECLARE
    definition TEXT := pg_get_functiondef(
        'public.record_enterprise_usage_purchase(uuid,text,integer,bigint,text,uuid)'::regprocedure);
    original TEXT := 'WHERE is_active AND lower(email) = lower(account_email)';
    revised TEXT := 'WHERE is_active AND access_type = ''agreement'' AND lower(email) = lower(account_email)';
BEGIN
    IF position(original IN definition) > 0 THEN
        EXECUTE replace(definition, original, revised);
    ELSIF position(revised IN definition) = 0 THEN
        RAISE EXCEPTION 'Unexpected purchase function. Review the current agreement check before migration.';
    END IF;
END;
$migration$;
COMMIT;
