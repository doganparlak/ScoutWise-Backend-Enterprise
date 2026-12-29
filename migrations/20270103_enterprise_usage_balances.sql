CREATE VIEW public.enterprise_usage_balances WITH (security_invoker=true) AS
WITH events AS (
  SELECT user_id,grant_id,
    count(*) FILTER (WHERE reserved_until IS NULL) AS used,
    count(*) FILTER (WHERE reserved_until > now()) AS pending
  FROM public.enterprise_usage_events GROUP BY user_id,grant_id
)
SELECT u.email,
  coalesce(sum(CASE WHEN g.source='welcome' THEN g.quantity ELSE coalesce(p.bonus_quantity,0) END),0)::bigint AS gift_uses,
  coalesce(sum(coalesce(p.quantity,t.quantity)),0)::bigint AS purchased_uses,
  coalesce(sum(e.used),0)::bigint AS consumed_uses,
  coalesce(sum(coalesce(o.revoked_uses,t.revoked_uses)),0)::bigint AS refunded_uses,
  coalesce(sum(e.pending) FILTER (WHERE g.expires_at IS NULL OR g.expires_at>now()),0)::bigint AS pending_uses,
  coalesce(sum(g.quantity-coalesce(e.used,0)-coalesce(e.pending,0))
    FILTER (WHERE g.expires_at IS NULL OR g.expires_at>now()),0)::bigint AS remaining_uses
FROM public.enterprise_users u
LEFT JOIN public.enterprise_usage_grants g ON g.user_id=u.id
LEFT JOIN events e ON e.user_id=u.id AND e.grant_id=g.id
LEFT JOIN public.enterprise_usage_purchases p ON p.user_id=u.id AND p.grant_id=g.id
LEFT JOIN public.enterprise_orders o ON o.id=p.order_id AND o.user_id=u.id
LEFT JOIN public.enterprise_orders t ON t.test_grant_id=g.id AND t.user_id=u.id
WHERE u.is_email_verified AND NOT EXISTS (
  SELECT 1 FROM public.enterprise_auth_allowlist a
  WHERE a.is_active AND lower(a.email)=lower(u.email) AND coalesce(a.access_type,'agreement')='agreement'
)
GROUP BY u.id,u.email;
REVOKE ALL ON public.enterprise_usage_balances FROM PUBLIC, anon, authenticated, service_role;
