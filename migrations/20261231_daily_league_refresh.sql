-- Bring only old 48-hour schedules forward. Leave finished seasons and retries alone.
UPDATE public.league_season_summaries
SET next_refresh_at = computed_at + INTERVAL '24 hours'
WHERE status = 'ready' AND next_refresh_at = computed_at + INTERVAL '2 days';
