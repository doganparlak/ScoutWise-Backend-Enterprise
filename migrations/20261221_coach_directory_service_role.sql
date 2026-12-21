GRANT SELECT, INSERT ON public.enterprise_coach_images TO service_role;
GRANT UPDATE (coach_id, coach_name, image_url, image_status, search_text, profile_data,
              last_fetched_at, updated_at, last_fetch_error, fetch_attempt_count, last_verified_at)
ON public.enterprise_coach_images TO service_role;
