-- Deploy the view-compatible refund query to ALL backend instances before running.
-- A PostgreSQL view does not carry the primary key required by the old GROUP BY.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $rename$
DECLARE
    old_name constant text := 'public.enterprise_iyzico_sandbox_orders';
    new_name constant text := 'public.enterprise_orders';
    source_oid oid := to_regclass(old_name);
    target_oid oid := to_regclass(new_name);
    definition text := pg_get_functiondef(
        'public.record_enterprise_usage_purchase(uuid,text,integer,bigint,text,uuid)'::regprocedure);
    role_name text;
BEGIN
    IF target_oid IS NULL THEN
        IF NOT EXISTS (SELECT FROM pg_class WHERE oid = source_oid AND relkind = 'r'
                        AND relrowsecurity AND relowner = current_user::regrole) THEN
            RAISE EXCEPTION 'Expected an RLS-protected order table owned by the migration role';
        END IF;
        ALTER TABLE public.enterprise_iyzico_sandbox_orders RENAME TO enterprise_orders;
        -- Keep sandbox records and the existing purchase reference namespace intact.
        CREATE VIEW public.enterprise_iyzico_sandbox_orders WITH (security_invoker = true)
            AS SELECT * FROM public.enterprise_orders;
        REVOKE ALL ON public.enterprise_iyzico_sandbox_orders FROM PUBLIC;
        FOR role_name IN
            SELECT DISTINCT r.rolname FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) a
            JOIN pg_roles r ON r.oid = a.grantee
            WHERE c.oid = to_regclass(old_name) AND r.oid <> c.relowner
        LOOP
            EXECUTE format('REVOKE ALL ON public.enterprise_iyzico_sandbox_orders FROM %I', role_name);
        END LOOP;
        target_oid := source_oid;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_class t JOIN pg_depend d ON d.refobjid = t.oid
        JOIN pg_rewrite rw ON rw.oid = d.objid AND d.classid = 'pg_rewrite'::regclass
        JOIN pg_class v ON v.oid = rw.ev_class
        WHERE t.oid = target_oid AND t.relkind = 'r' AND t.relrowsecurity
          AND v.oid = to_regclass(old_name) AND v.relkind = 'v'
          AND 'security_invoker=true' = ANY(v.reloptions)
    ) THEN
        RAISE EXCEPTION 'Unexpected order relation or compatibility view';
    END IF;
    IF position(old_name IN definition) > 0 THEN
        EXECUTE replace(definition, old_name, new_name);
    ELSIF position(new_name IN definition) = 0 THEN
        RAISE EXCEPTION 'Unexpected purchase function';
    END IF;
END;
$rename$;
COMMIT;
