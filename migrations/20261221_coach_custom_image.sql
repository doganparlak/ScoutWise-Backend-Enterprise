ALTER TABLE public.enterprise_coach_images
    ADD COLUMN IF NOT EXISTS custom_image_url text;
