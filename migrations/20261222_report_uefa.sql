-- Include UEFA Champions League, Europa League and Conference League in peer refresh.
DO $migration$
DECLARE
  definition text := pg_get_functiondef('public.scoutwise_refresh_report_peers_v1(bigint[])'::regprocedure);
  old_filter text := $f$d.league_sub_type='domestic'$f$;
BEGIN
  IF position('d.league_id IN (2,5,2286)' in definition) = 0 THEN
    IF array_length(string_to_array(definition, old_filter),1) <> 4 THEN
      RAISE EXCEPTION 'Unexpected peer refresh filters';
    END IF;
    EXECUTE replace(definition, old_filter, '(' || old_filter || ' OR d.league_id IN (2,5,2286))');
    DELETE FROM public.scoutwise_report_peer_leagues_v1 WHERE league_id IN (2,5,2286);
  END IF;
END
$migration$;
