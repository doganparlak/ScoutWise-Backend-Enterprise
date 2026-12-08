"""Pin self-serve league analysis to the match data the account has unlocked."""
import json

from fastapi import HTTPException
from sqlalchemy import text

from api_module.enterprise_usage import UsageReservation, commit_usage_work, reserve_usage
from .insights import SCOPED_VERSION, SEASON_SUMMARY_VERSION, format_summary, requested_cached_rebuild
from .metrics import Aggregate, PERIOD_ZONE
from .periods import select_completed_periods
from .player_rankings import finalize_page, preset_page, ranked_page
from .stages import EUROPEAN_LEAGUES, SCOPES
from .team_derived import build_team_derived


def analysis_scope(league, scope):
    european = league in EUROPEAN_LEAGUES
    active = scope or ('league' if european else 'overall')
    if active not in SCOPES or (not european and active != 'overall'):
        raise ValueError('Invalid competition scope')
    return active


def current_unlock(db, params):
    return db.execute(text('''SELECT revision FROM public.enterprise_league_analysis_unlocks
        WHERE user_id=:user_id AND league_id=:league AND season_id=:season'''), params).scalar_one_or_none()


def published_source(db, params):
    # The worker marks the summary processing before touching contributions, and
    # takes an exclusive lock on this row when it publishes. Hold a shared lock
    # through capture so the archive and fingerprint describe the same data.
    return db.execute(text('''SELECT league_id, season_id, status, computed_at, next_refresh_at,
        fixture_count, calculation_version, coverage, last_error,
        team_metrics, metric_catalog, team_best_players, league_best_player, metric_player_awards
        FROM league_season_summaries WHERE league_id=:league AND season_id=:season FOR SHARE'''), params).mappings().first()


def match_revision(db, params):
    return db.execute(text('''SELECT
        md5(string_agg(jsonb_build_array(fixture_id, source_fingerprint,
            extract(epoch FROM kickoff_at), coverage->>'scope')::text, ',' ORDER BY fixture_id)) AS revision,
        max(kickoff_at) AS matches_through
        FROM league_match_contributions
        WHERE league_id=:league AND season_id=:season AND included_in_aggregation'''), params).mappings().one()


def capture_version(db, params, row, matches_through):
    exists = db.execute(text('''SELECT 1 FROM public.enterprise_league_analysis_versions
        WHERE league_id=:league AND season_id=:season AND revision=:revision'''), params).scalar_one_or_none()
    if exists:
        return True
    rankings = dict(db.execute(text('''SELECT scope, payload FROM enterprise_league_player_rankings
        WHERE league_id=:league AND season_id=:season AND source_computed_at=:published'''),
        {**params, 'published': row['computed_at']}).all())
    european = params['league'] in EUROPEAN_LEAGUES
    scopes = SCOPES if european else ('overall',)
    if any(scope not in rankings for scope in scopes):
        return False
    periods = db.execute(text('''SELECT period_start, period_end, fixture_count, computed_at, status,
        team_best_players, league_best_player, metric_player_awards, coverage
        FROM league_biweekly_summaries WHERE league_id=:league AND season_id=:season'''), params).mappings()
    periods = [dict(period) for period in periods]
    source = db.execute(text('''SELECT team_contributions, coverage->>'scope' AS scope
        FROM league_match_contributions WHERE league_id=:league AND season_id=:season
        AND included_in_aggregation ORDER BY kickoff_at, fixture_id'''), params).mappings().all()
    derived = {}
    for scope in scopes:
        phases = ('league', 'knockout') if scope == 'overall' else (scope,)
        selected = (match for match in source if not european or match['scope'] in phases)
        derived[scope] = build_team_derived(selected)
    db.execute(text('''INSERT INTO public.enterprise_league_analysis_versions
        (league_id, season_id, revision, matches_through, summary, rankings)
        VALUES (:league, :season, :revision, :matches_through, CAST(:summary AS jsonb), CAST(:rankings AS jsonb))
        ON CONFLICT (league_id, season_id, revision) DO NOTHING'''), {
        **params, 'matches_through': matches_through,
        'summary': json.dumps({'row': dict(row), 'periods': periods, 'derived': derived}, default=str, allow_nan=False),
        'rankings': json.dumps(rankings, allow_nan=False),
    })
    return True


def empty_response(payload, scope, status):
    season = Aggregate().finish()
    season.pop('player_rating_totals', None)
    season.update(status=status, computed_at=None)
    return {'leagueId': payload.leagueId, 'seasonId': payload.seasonId, 'season': season,
            'scope': scope, 'biweekly': None, 'periods': [], 'selectedPeriodStart': None,
            'periodTimezone': str(PERIOD_ZONE), 'refreshing': status in {'pending', 'processing'}}


def account_analysis(db, user_id, payload):
    league, season = payload.leagueId, payload.seasonId
    scope = analysis_scope(league, payload.scope)
    params = {'league': league, 'season': season, 'user_id': user_id}
    # Serialize a customer's view and unlock changes, including retries from
    # multiple tabs. The usage entry and unlocked-version pointer commit together.
    db.execute(text('SELECT id FROM public.enterprise_users WHERE id=:user_id FOR UPDATE'), params)
    unlocked = current_unlock(db, params)
    row = published_source(db, params)
    if row is None:
        raise ValueError('Open the league standings before requesting its statistics')
    expected_version = SCOPED_VERSION if league in EUROPEAN_LEAGUES else SEASON_SUMMARY_VERSION
    if not unlocked and row['calculation_version'] < expected_version:
        db.rollback()
        if requested_cached_rebuild(db, row):
            return account_analysis(db, user_id, payload)
        return empty_response(payload, scope, 'failed' if row['status'] == 'failed' else 'pending')

    latest = None
    if row['status'] == 'ready' and row['computed_at'] and row['calculation_version'] >= expected_version:
        latest = match_revision(db, params)
    available = latest['revision'] if latest else None
    if payload.refreshRevision and payload.refreshRevision != available and payload.refreshRevision != unlocked:
        raise HTTPException(409, 'League data changed. Check the available update again.')
    eligible = available and (not unlocked or payload.refreshRevision == available)
    reservation = None
    if eligible and available != unlocked:
        archive_params = {**params, 'revision': available}
        if not capture_version(db, archive_params, row, latest['matches_through']):
            if not unlocked:
                return empty_response(payload, scope, 'pending')
        else:
            legacy = not unlocked and db.execute(text('''SELECT EXISTS (
                SELECT 1 FROM public.enterprise_usage_events WHERE user_id=:user_id
                AND action_type='league_analysis' AND action_key=:legacy AND reserved_until IS NULL
            )'''), {**params, 'legacy': f'{league}:{season}'}).scalar_one()
            if not legacy:
                reservation = UsageReservation(reserve_usage(db, user_id, 'league_analysis', f'{league}:{season}:{available}'))
            db.execute(text('''INSERT INTO public.enterprise_league_analysis_unlocks
                (user_id, league_id, season_id, revision) VALUES (:user_id, :league, :season, :revision)
                ON CONFLICT (user_id, league_id, season_id) DO UPDATE SET revision=EXCLUDED.revision'''), archive_params)
            unlocked = available
    if not unlocked:
        return empty_response(payload, scope, row['status'])

    archived = db.execute(text('''SELECT summary, matches_through FROM public.enterprise_league_analysis_versions
        WHERE league_id=:league AND season_id=:season AND revision=:revision'''),
        {**params, 'revision': unlocked}).mappings().one()
    data = archived['summary']
    result = format_summary(db, data['row'], data['periods'], payload.periodStart, scope, archived_derived=data['derived'])
    result.update(revision=unlocked, matchesThrough=archived['matches_through'],
                  refreshRevision=available if available != unlocked else None)
    if reservation is not None:
        commit_usage_work(db, reservation)
    else:
        db.commit()
    return result


def account_rankings(db, user_id, payload):
    scope = analysis_scope(payload.leagueId, payload.scope)
    params = {'league': payload.leagueId, 'season': payload.seasonId, 'scope': scope, 'user_id': user_id}
    archived = db.execute(text('''SELECT version.rankings->:scope AS rankings,
        version.summary->'row'->>'computed_at' AS computed_at,
        CASE WHEN version.summary->'row'->'coverage' ? 'stageSummaries'
             THEN version.summary->'row'->'coverage'->'stageSummaries'->:scope->'periods'
             ELSE version.summary->'periods' END AS periods
        FROM public.enterprise_league_analysis_unlocks unlocked
        JOIN public.enterprise_league_analysis_versions version USING (league_id, season_id, revision)
        WHERE user_id=:user_id AND league_id=:league AND season_id=:season'''), params).mappings().first()
    if not archived:
        return {'status': 'pending', 'refreshing': True, 'metric_catalog': [], 'rows': [], 'total': 0,
                'offset': payload.offset, 'limit': payload.limit, 'computed_at': None, 'scope': scope}
    data = archived['rankings']
    if payload.preset:
        chosen = None
        page = preset_page(data, payload.preset, payload.metric, payload.direction, payload.offset, payload.limit,
                           payload.teamId, payload.columns, mode=payload.mode, query=payload.query,
                           cell_context=payload.cellContext, averages=payload.averages, standouts=payload.standouts)
        season_winner = biweekly_winner = None
    else:
        _, chosen = select_completed_periods(archived['periods'] or [], payload.periodStart)
        page = ranked_page(data, payload.metric, payload.mode, payload.direction, payload.offset, payload.limit)
        award_data = {**data, 'players': [player for player in data['players']
            if player['appearances'] * 2 >= player['teamMatches']]}
        leaders = ranked_page(award_data, payload.metric, payload.mode, limit=1)['rows']
        season_winner = leaders[0] if leaders else None
        biweekly_winner = data.get('period_awards', {}).get(str(chosen), {}).get(payload.metric, {}).get(payload.mode)
    page.update(source_computed_at=archived['computed_at'], season_winner=season_winner, biweekly_winner=biweekly_winner)
    return finalize_page(db, page, scope, 'ready', chosen, payload.exportRows and bool(payload.preset))
