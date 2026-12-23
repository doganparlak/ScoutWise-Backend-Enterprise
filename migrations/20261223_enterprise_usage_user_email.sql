BEGIN;
SET LOCAL lock_timeout = '5s';

-- Snapshot only. The existing user_id and composite grant FK remain authoritative.
ALTER TABLE public.enterprise_usage_grants ADD COLUMN IF NOT EXISTS user_email text;
ALTER TABLE public.enterprise_usage_events ADD COLUMN IF NOT EXISTS user_email text;

UPDATE public.enterprise_usage_grants g SET user_email = u.email
FROM public.enterprise_users u WHERE u.id = g.user_id AND g.user_email IS NULL;
UPDATE public.enterprise_usage_events e SET user_email = g.user_email
FROM public.enterprise_usage_grants g
WHERE (g.user_id, g.id) = (e.user_id, e.grant_id) AND e.user_email IS NULL;

ALTER TABLE public.enterprise_usage_grants ALTER COLUMN user_email SET NOT NULL;
ALTER TABLE public.enterprise_usage_events ALTER COLUMN user_email SET NOT NULL;

CREATE OR REPLACE FUNCTION public.enterprise_usage_email_snapshot()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.user_email IS DISTINCT FROM OLD.user_email THEN
            RAISE EXCEPTION 'Cannot change usage identity' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_TABLE_NAME = 'enterprise_usage_grants' THEN
        -- Preserve the earliest recorded signup address across later purchases.
        SELECT COALESCE(
            (SELECT g.user_email FROM public.enterprise_usage_grants g
             WHERE g.user_id = u.id ORDER BY g.id LIMIT 1),
            (SELECT v.email FROM public.enterprise_email_verification_codes v
             WHERE v.user_id = u.id ORDER BY v.created_at, v.id LIMIT 1),
            u.email
        ) INTO NEW.user_email
        FROM public.enterprise_users u WHERE u.id = NEW.user_id;
    ELSE
        SELECT g.user_email INTO NEW.user_email
        FROM public.enterprise_usage_grants g
        WHERE g.id = NEW.grant_id AND g.user_id = NEW.user_id;
    END IF;
    IF NULLIF(btrim(NEW.user_email), '') IS NULL THEN
        RAISE EXCEPTION 'Missing usage account email' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.enterprise_usage_email_snapshot() FROM PUBLIC;

CREATE OR REPLACE TRIGGER enterprise_usage_grant_email
BEFORE INSERT OR UPDATE OF user_id, user_email ON public.enterprise_usage_grants
FOR EACH ROW EXECUTE FUNCTION public.enterprise_usage_email_snapshot();

CREATE OR REPLACE TRIGGER enterprise_usage_event_email
BEFORE INSERT OR UPDATE OF user_id, user_email ON public.enterprise_usage_events
FOR EACH ROW EXECUTE FUNCTION public.enterprise_usage_email_snapshot();

COMMIT;
