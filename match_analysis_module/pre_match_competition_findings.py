"""Competition-specific evidence for the independently sampled pre-match teams."""
import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from api_module.database import benchmark_engine
from standings_module.metrics import normalize_fixture
from standings_module.team_derived import build_team_derived

VERSION = 6
_LOG = logging.getLogger(__name__)


def finding_snapshots(fixtures, full_fixtures):
    """Reuse the fixture detail responses collected for the squad report."""
    details = {row.get('id'): row for row in full_fixtures if row.get('id')}
    rows = {}
    for fixture in fixtures:
        raw = details.get(fixture.get('id'))
        if not raw:
            continue
        try:
            contribution = normalize_fixture({**fixture, **raw})
        except (ValueError, TypeError, KeyError):
            continue
        rows[fixture['id']] = {**contribution, 'league': fixture.get('league'),
                               'season': fixture.get('season'), 'stage': raw.get('stage')}
    return rows


def _stored_snapshots(usages):
    ids = {value for usage in usages for value in usage.get('selected_fixture_ids', [])}
    if not ids:
        return {}
    try:
        with benchmark_engine.connect() as db:
            rows = db.execute(text("""
                SELECT fixture_id, league_id, season_id, kickoff_at, team_contributions, player_contributions,
                       coverage->>'scope' AS phase
                FROM league_match_contributions
                WHERE fixture_id=ANY(CAST(:ids AS bigint[])) AND included_in_aggregation=TRUE
            """), {'ids': list(ids)}).mappings()
            return {row['fixture_id']: dict(row) for row in rows}
    except (SQLAlchemyError, OSError):
        _LOG.warning('Saved pre-match competition inputs unavailable')
        return {}


def _profile_lineups(row, roster, team_id):
    from match_report_module.report import _categorize, PLAYER_METRIC_CATEGORY
    lineups = []
    for player in row.get('player_contributions') or []:
        pid = int(player['playerId'])
        if int(player['teamId']) != team_id or not player.get('minutes') or (roster and pid not in roster):
            continue
        info = roster.get(pid, {})
        values = {**(player.get('metrics') or {}), 'Minutes Played': player['minutes']}
        if player.get('rating') is not None:
            values['Rating'] = player['rating']
        categories, extras = _categorize([{'name': k, 'data': {'value': v}} for k, v in values.items()],
                                         PLAYER_METRIC_CATEGORY)
        position = info.get('position_id')
        lineups.append({'team_id': team_id, 'player_id': pid,
                        'player_name': info.get('player_name') or player.get('name'),
                        'player_image_url': info.get('player_image_url') or player.get('imageUrl'),
                        'position_id': position, 'position_name': info.get('position_name') or
                        {24: 'Goalkeeper', 25: 'Defender', 26: 'Midfielder', 27: 'Attacker'}.get(position, ''),
                        'categories': categories,
                        'expected_metrics': [m for m in extras if m['name'].startswith('Expected ')]})
    return lineups


def build_scoped_findings(usages, lang, fixture, snapshots=None):
    from match_report_module.report import (_team_player_metric_reports, build_team_report_attack_profile,
                                            build_team_report_defense_profile)
    from match_report_module.team_profile_comparison import (
        _attach_competition_matches, _competition_badge, _competition_scopes, _finding_metrics,
        _finding_options, _paired_performance, TEAM_FINDING_SIZES,
    )

    rows = snapshots if snapshots is not None else _stored_snapshots(usages)
    output = {}
    for usage in usages:
        team_id = int(usage['team_id'])
        roster = {int(p["player_id"]): p for p in usage.get("players") or [] if p.get("player_id")}
        reports = []
        results = {row['fixture_id']: row for row in usage.get('results', []) if row.get('fixture_id')}
        ids = usage.get('selected_fixture_ids') or list(results)
        # Saved reports can be missing contributions. Preserve the original
        # sample rather than silently shortening the selected ten.
        if not ids or any(fid not in rows for fid in ids):
            continue
        for fid in ids:
            row = rows[fid]
            result = results.get(fid, {})
            league = row.get('league') or {'id': row['league_id'], 'name': result.get('league_name')}
            if league['id'] == (fixture.get('league') or {}).get('id'):
                league = {**fixture['league'], **league}
            stage = row.get('stage') or ({'type_id': 225} if row.get('phase') == 'qualifying' else {})
            derived = build_team_derived([row], include_profile_rates=True)['teams']
            teams = [{'id': int(tid), 'categories': {'recorded': [
                {'name': name, 'value': value} for name, value in {
                    **(data.get('metrics') or {}),
                    **{name: metric['perMatch'] for name, metric in derived.get(str(tid), {}).items()},
                }.items()
            ]}} for tid, data in (row['team_contributions'] or {}).items()]
            reports.append({'fixture': {'id': fid, 'starting_at': str(row['kickoff_at'])},
                            'league': league, 'season': row.get('season') or {'id': row['season_id']},
                            'stage': stage, 'teams': teams, 'lineups': _profile_lineups(row, roster, team_id)})
        scopes = []
        for (league, season, phase), selected in _competition_scopes(reports).items():
            own, opponent = _paired_performance(selected, team_id)
            metrics = _finding_metrics(own, opponent)
            prepared = _team_player_metric_reports(selected)
            profiles = {}
            for side, builder in [('attack', build_team_report_attack_profile), ('defence', build_team_report_defense_profile)]:
                profile = builder(selected, team_id, {}, lang, include_analysis=False, prepared_player_reports=prepared)
                profiles[side] = profile
            _attach_competition_matches(selected, team_id, (*profiles.values(), {'themes': [{'metrics': list(metrics.values())}]}))
            badge = _competition_badge(league, season, phase, selected)
            for profile in profiles.values():
                for theme in profile['themes']:
                    for cell in theme['metrics']:
                        if not cell.get('competitionMatches') and cell.get('matchesCovered'):
                            from standings_module.metrics import numeric
                            value = numeric(str(cell.get('value', '')).strip('%'))
                            if value is not None:
                                cell['competitionMatches'] = [{**badge, 'value': value, 'covered': cell['matchesCovered'],
                                                               'percentile': None, 'benchmarkSize': 0}]
            metrics = {name: metric for name, metric in metrics.items() if metric.get('competitionMatches')}
            strength, weakness = _finding_options(own, opponent, lang, metrics, sizes=TEAM_FINDING_SIZES)
            scopes.append({'competition': badge, 'attack': profiles['attack']['themes'],
                           'defence': profiles['defence']['themes'],
                           'contributors': {side: profile['players'] for side, profile in profiles.items()},
                           'strength': strength['themes'], 'weakness': weakness['themes']})
        if scopes:
            preferred = (fixture.get('league') or {}).get('id')
            output[str(team_id)] = sorted(scopes, key=lambda row: (
                row['competition']['id'] != preferred, -row['competition']['matchCount']))
    return output


def plan_findings(scoped):
    """Provide the default competition's findings to the fixture-wide plan."""
    return {team: {side: [
        {'id': card['findingId'], 'title': card['title'], 'description': card['description'],
         'competition': scopes[0]['competition']['name'], 'metrics': [
             {'metric_name': metric['sourceKey'], 'value': metric['competitionMatches'][0]['value'],
              'percentile': metric['competitionMatches'][0]['percentile'],
              'context_only': metric.get('detail') == 'context'} for metric in card['metrics']
         ]} for card in scopes[0][side]
    ] for side in ('strength', 'weakness')} for team, scopes in scoped.items() if scopes}
