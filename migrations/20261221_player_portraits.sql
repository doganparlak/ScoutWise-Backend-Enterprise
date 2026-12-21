ALTER TABLE public.enterprise_player_images ADD COLUMN IF NOT EXISTS custom_image_url text;

CREATE OR REPLACE VIEW public.enterprise_player_portraits
WITH (security_invoker = true) AS
SELECT player_id, player_name, portrait AS image_url,
       CASE WHEN portrait IS NULL THEN 'missing' ELSE 'available' END AS image_status
FROM public.enterprise_player_images
CROSS JOIN LATERAL (
    SELECT COALESCE(
        CASE WHEN image_status = 'available' AND image_url NOT ILIKE '%placeholder%'
             THEN NULLIF(btrim(image_url), '') END,
        CASE WHEN custom_image_url LIKE 'https://%' AND custom_image_url NOT ILIKE '%placeholder%'
             THEN custom_image_url END
    ) AS portrait
) resolved;

REVOKE ALL ON public.enterprise_player_portraits FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.enterprise_player_portraits TO service_role;
