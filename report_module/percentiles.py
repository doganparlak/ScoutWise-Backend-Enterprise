"""Domestic and UEFA club report benchmarks from stored per-appearance averages.

No metric is zero-filled. A player's league stints are combined before rates
are derived. Percentiles use equal player weights, tied midranks, and the same
300-minute and top-two/20-percentage-point position rules on both sides.
"""
from report_module.position_groups import ROLE_GROUP, comparison_groups
from report_module.rate_evidence import apply_merged_rates, key as rate_key, rate_value
import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from math import isfinite
from time import perf_counter

from sqlalchemy import text
from api_module.database import benchmark_engine
from scoutwise_pro_module.team_fit import eligible_roles

MIN_MINUTES = 300
MIN_PEERS = 5
BENCHMARK_VERSION = 12

# Explicit source mappings avoid guessing formulas from display labels.
COUNTS = {
    'Goals': 'goals', 'Assists': 'assists', 'Penalties Won': 'penalties_won',
    'Touches': 'touches', 'Big Chances Created': 'big_chances_created',
    'Dribble Attempts': 'dribble_attempts', 'Successful Dribbles': 'successful_dribbles',
    'Man Of Match': 'man_of_match', 'Fouls Drawn': 'fouls_drawn',
    'Offsides Provoked': 'offsides_provoked', 'Shots Total': 'shots_total',
    'Shots On Target': 'shots_on_target', 'Expected Goals': 'expected_goals',
    'Expected Goals On Target': 'expected_goals_on_target', 'Hit Woodwork': 'hit_woodwork',
    'Penalties Scored': 'penalties_scored', 'Long Balls': 'long_balls',
    'Long Balls Won': 'long_balls_won', 'Total Crosses': 'total_crosses',
    'Accurate Crosses': 'accurate_crosses', 'Passes': 'passes',
    'Accurate Passes': 'accurate_passes', 'Backward Passes': 'backward_passes',
    'Key Passes': 'key_passes', 'Passes In Final Third': 'passes_in_final_third',
    'Through Balls': 'through_balls', 'Through Balls Won': 'through_balls_won',
    'Interceptions': 'interceptions', 'Tackles': 'tackles', 'Tackles Won': 'tackles_won',
    'Last Man Tackle': 'last_man_tackle', 'Blocked Shots': 'blocked_shots',
    'Clearances': 'clearances', 'Clearance Offline': 'clearance_offline',
    'Ball Recovery': 'ball_recovery', 'Aerials': 'aerials', 'Aerials Won': 'aerials_won',
    'Total Duels': 'total_duels', 'Duels Won': 'duels_won',
    'Goals Conceded': 'goals_conceded', 'Penalties Committed': 'penalties_committed',
    'Penalties Missed': 'penalties_missed', 'Shots Off Target': 'shots_off_target',
    'Big Chances Missed': 'big_chances_missed', 'Aerials Lost': 'aerials_lost',
    'Duels Lost': 'duels_lost', 'Fouls': 'fouls', 'Dispossessed': 'dispossessed',
    'Dribbled Past': 'dribbled_past', 'Turn Over': 'turn_over',
    'Possession Lost': 'possession_lost', 'Offsides': 'offsides', 'Own Goals': 'own_goals',
    'Error Lead To Goal': 'error_lead_to_goal', 'Error Lead To Shot': 'error_lead_to_shot',
    'Yellow Cards': 'yellow_cards', 'Yellow & Red Cards': 'yellow_red_cards',
    'Red Cards': 'red_cards', 'Saves': 'saves', 'Saves Insidebox': 'saves_insidebox',
    'Penalties Saved': 'penalties_saved', 'Punches': 'punches', 'Good High Claim': 'good_high_claim',
}
NEGATIVE = {
    'Goals Conceded', 'Penalties Committed', 'Penalties Missed', 'Shots Off Target',
    'Big Chances Missed', 'Aerials Lost', 'Duels Lost', 'Fouls', 'Dispossessed',
    'Dribbled Past', 'Turn Over', 'Possession Lost', 'Offsides', 'Own Goals',
    'Error Lead To Goal', 'Error Lead To Shot', 'Yellow Cards', 'Yellow & Red Cards', 'Red Cards',
}
# Stored xG/xGoT per-match averages follow the same per-90 normalization
# as other volume metrics. Shooting performance remains a source average.
XG_AVERAGES = {'expected_goals', 'expected_goals_on_target'}
COVERED_AVERAGES = {'shooting_performance'}
# Numerator, denominator(s), minimum reconstructed attempts. Aerial attempts
# use won + lost, matching the existing report validation rule.
RATIOS = {
    'Accurate Passes (%)': ('accurate_passes', ('passes',), 20),
    'Long Balls Won (%)': ('long_balls_won', ('long_balls',), 10),
    'Successful Crosses (%)': ('accurate_crosses', ('total_crosses',), 10),
    'Dribble Accuracy (%)': ('successful_dribbles', ('dribble_attempts',), 10),
    'Tackles Won (%)': ('tackles_won', ('tackles',), 10),
    'Duels Won (%)': ('duels_won', ('total_duels',), 10),
    'Aerials Won (%)': ('aerials_won', ('aerials_won', 'aerials_lost'), 10),
    'Shots On Target (%)': ('shots_on_target', ('shots_total',), 5),
    'Goal Conversion (%)': ('goals', ('shots_total',), 5),
    'On-Target to Goal Conversion (%)': ('goals', ('shots_on_target',), 5),
    # Shot quality uses matched xG/shot observations from _rate_inputs.
    # Never reconstruct it from per-stat averages with different coverage.
    'Shot Quality (%)': ('expected_goals', ('shots_total',), 5),
    'On-Target Shot Quality (%)': ('expected_goals_on_target', ('shots_on_target',), 5),
    'Assist Efficiency (%)': ('assists', ('key_passes',), 20),
}


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if isfinite(result) and result >= 0 else None
    except (ValueError, TypeError):
        return None


def aggregate(rows):
    """One league + player + gender. Require complete stint coverage per metric."""
    matches = [number(r.get('match_count')) for r in rows]
    minutes = [number((r.get('stats') or {}).get('minutes_played')) for r in rows]
    if not rows or any(m is None or m <= 0 or t is None or t <= 0 for m, t in zip(matches, minutes)):
        return None
    total_matches = sum(matches)
    total_minutes = round(sum(m * t for m, t in zip(matches, minutes)), 8)
    keys = set.intersection(*(set((r.get('stats') or {}).keys()) for r in rows))
    totals = {}
    for key in keys:
        values = [number(r['stats'][key]) for r in rows]
        if all(v is not None for v in values):
            totals[key] = round(sum(v * m for v, m in zip(values, matches)), 8)
    counts = defaultdict(float)
    for row in rows:
        for role, count in (row.get('position_counts') or {}).items():
            if (value := number(count)) is not None:
                counts[role] += value
    metrics = {}
    for label, key in COUNTS.items():
        if key in totals and key not in COVERED_AVERAGES:
            total = totals[key]
            metrics[label] = {'value': total * 90 / total_minutes, 'perMatch': total / total_matches,
                              'total': total, 'basis': 'per90', 'lowerIsBetter': label in NEGATIVE,
                              'rankable': True}
    merged_values = {key: total / total_matches for key, total in totals.items()}
    for label in RATIOS:
        merged_values.setdefault(rate_key(label), None)
    evidence = apply_merged_rates(merged_values, [r.get('stats') or {} for r in rows], matches)
    for label, (_, _, minimum) in RATIOS.items():
        state = evidence['rates'].get(rate_key(label))
        value = rate_value(label, state)
        if value is None:
            continue
        denominator = state['denominator']
        metrics[label] = {'value': value, 'basis': 'percentage', 'attempts': denominator,
                          'minimumAttempts': minimum, 'rankable': denominator >= minimum,
                          'lowerIsBetter': False}
    # Incomplete volume totals must not appear as complete per-90 counts.
    for label in list(metrics):
        source_key = COUNTS.get(label)
        if source_key not in XG_AVERAGES and merged_values.get(source_key, 'available') is None:
            metrics.pop(label)
    metrics['Match Count'] = {'value': total_matches, 'basis': 'context', 'rankable': False, 'lowerIsBetter': False}
    metrics['Minutes Played'] = {'value': total_minutes, 'basis': 'context', 'rankable': False, 'lowerIsBetter': False}
    if 'captain' in totals:
        metrics['Captain'] = {'value': totals['captain'] / total_matches * 100, 'basis': 'percentage',
                              'rankable': False, 'lowerIsBetter': False}
    if 'rating' in totals and len(rows) == 1:
        rating = totals['rating'] / total_matches
        if 0 <= rating <= 10:
            metrics['Rating'] = {'value': rating, 'basis': 'rating', 'rankable': len(rows) == 1, 'lowerIsBetter': False}
    # Shooting performance is a signed average: retain negative observations
    # and rank higher values as better, without converting it into a volume.
    shooting_values = []
    for row in rows:
        raw = (row.get('stats') or {}).get('shooting_performance')
        try:
            value = float(raw) if not isinstance(raw, bool) else float('nan')
        except (ValueError, TypeError):
            break
        if not isfinite(value):
            break
        shooting_values.append(value)
    if len(shooting_values) == len(rows):
        metrics['Shooting Performance'] = {
            'value': sum(value * count for value, count in zip(shooting_values, matches)) / total_matches,
            'basis': 'coveredAverage', 'rankable': True, 'lowerIsBetter': False,
        }
    roles = eligible_roles({'position_counts': dict(counts)})
    return {'playerId': int(rows[0]['player_id']), 'gender': rows[0].get('gender'),
            'roles': roles, 'comparisonGroups': comparison_groups(roles), 'minutes': total_minutes,
            'matches': total_matches, 'metrics': metrics}


def rank(value, distribution, lower=False):
    """Tie-aware midrank. Constant distributions have no discriminative rank."""
    if len(distribution) < MIN_PEERS or distribution[0] == distribution[-1]:
        return None
    score = 100 * (bisect_left(distribution, value) + bisect_right(distribution, value)) / (2 * len(distribution))
    return round(100 - score if lower else score, 1)


def profile_benchmarks(source, peers, groups=None):
    """One player per group; source must occupy exactly one slot in its pool."""
    benchmarks = {}
    for group in groups if groups is not None else source['comparisonGroups']:
        info = source['comparisonGroups'][group]
        pool = [p for p in peers if group in p['comparisonGroups'] and p['minutes'] >= MIN_MINUTES]
        metrics = {}
        for label, metric in source['metrics'].items():
            values = sorted(round(p['metrics'][label]['value'], 6) for p in pool
                            if label in p['metrics'] and p['metrics'][label]['rankable'])
            percentile = rank(round(metric['value'], 6), values, metric['lowerIsBetter']) if source['minutes'] >= MIN_MINUTES and metric['rankable'] else None
            metrics[label] = {**metric, 'percentile': percentile, 'peerCount': len(values)}
        benchmarks[group] = {**info, 'peerCount': len(pool), 'metrics': metrics}
    return benchmarks


def latest_domestic_scope(db, player_id, team_id, league_name):
    if not team_id:
        return None
    league_id = db.execute(text("""
        SELECT league_id
        FROM player_comp_season_data
        WHERE player_id = :player_id AND team_id = :team_id
          AND league_type = 'league' AND league_sub_type = 'domestic'
        ORDER BY season_id DESC NULLS LAST,
          (LOWER(BTRIM(league_name)) = :league_name) DESC NULLS LAST,
          updated_at DESC NULLS LAST, league_id
        LIMIT 1
    """), {'player_id': player_id, 'team_id': team_id, 'league_name': league_name}).scalar()
    return f'team:{league_id}:{team_id}' if league_id is not None else None


def build_domestic_percentiles(db, metadata, *, include_scopes=False):
    start = perf_counter()
    player_id = number(metadata.get('player_id'))
    if not player_id:
        return {'version': BENCHMARK_VERSION, 'competitions': [], 'computationMs': 0}
    uefa_ids = (2, 5, 2286)  # Champions, Europa and Conference League
    all_rows = db.execute(text("""SELECT player_id, team_id, team_name, league_id, league_name, league_image_path,
        league_type, league_sub_type, gender, match_count, position_counts, stats
        FROM player_comp_data
        WHERE player_id = :player_id
          AND (:include_scopes OR (league_type = 'league' AND (league_sub_type = 'domestic' OR league_id IN :uefa_ids)))
        ORDER BY league_id, team_id"""), {'player_id': int(player_id), 'include_scopes': include_scopes, 'uefa_ids': uefa_ids}).mappings().all()
    rows = [row for row in all_rows if row['league_type'] == 'league' and (row['league_sub_type'] == 'domestic' or row['league_id'] in uefa_ids)]
    league_ids = list({row['league_id'] for row in rows})
    if not league_ids and not include_scopes:
        return {'version': BENCHMARK_VERSION, 'competitions': [], 'computationMs': round((perf_counter()-start)*1000, 2)}
    # Only the selected player's stints are materialized in backend RAM.
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row['league_id'], row['player_id'], row['gender'])].append(row)
    profiles = {key: aggregate(stints) for key, stints in grouped.items()}
    sources, benchmark_targets = [], {}

    def collect_benchmarks(source, league_id, groups=None):
        key = str(len(sources))
        profile = dict(source)
        if groups is not None:
            profile['comparisonGroups'] = {group: source['comparisonGroups'][group] for group in groups}
        sources.append({'key': key, 'leagueId': league_id, 'profile': profile})
        benchmark_targets[key] = {}
        return benchmark_targets[key]

    competitions = []
    scopes = []
    preferred_scope = None

    def add_scope(source, rows, team_id=None):
        if not include_scopes or not source:
            return
        first = rows[0]
        scopes.append({
            'leagueId': first['league_id'], 'leagueName': first['league_name'],
            'leagueLogoUrl': next((row['league_image_path'] for row in rows if row['league_image_path']), None),
            **({'teamId': team_id} if team_id is not None else {}),
            'teams': list(dict.fromkeys(row['team_name'] for row in rows if row['team_name'])),
            'matches': source['matches'], 'minutes': source['minutes'],
            'metrics': {name: {key: metric[key] for key in ('value', 'basis', 'lowerIsBetter')}
                        for name, metric in source['metrics'].items()},
        })

    for league_id in sorted(league_ids):
        own_rows = [r for r in rows if r['league_id'] == league_id]
        genders = {r['gender'] for r in own_rows}
        if len(genders) != 1:
            continue
        gender = own_rows[0]['gender']
        source = profiles.get((league_id, int(player_id), gender))
        if not source:
            continue
        if len({row['team_id'] for row in own_rows}) > 1:
            add_scope(source, own_rows)
        role_metrics = collect_benchmarks(source, league_id)
        competitions.append({'leagueId': league_id, 'leagueName': own_rows[0]['league_name'],
            'leagueLogoUrl': next((r.get('league_image_path') for r in own_rows if r.get('league_image_path')), None),
            'teams': list(dict.fromkeys(r['team_name'] for r in own_rows)),
            'currentTeam': any(str(r['team_id']) == str(metadata.get('team_id')) for r in own_rows),
            'minutes': source['minutes'], 'matches': source['matches'], 'roles': source['roles'],
            'benchmarks': role_metrics})
    # The modal additionally exposes each league/team stint. Keep the league
    # cohort deduplicated, replacing this player's pooled profile with the
    # selected stint exactly once. Peers remain league-wide, not club-only.
    team_competitions = []
    domestic_stints = {}
    for competition in competitions:
        stints = defaultdict(list)
        for row in rows:
            if row['league_id'] == competition['leagueId']:
                stints[row['team_id']].append(row)
        for team_id, team_rows in stints.items():
            source = aggregate(team_rows)
            domestic_stints[(team_id, competition['leagueId'])] = source
            if not source or not source['roles']:
                continue
            team_competitions.append({**competition, 'teamId': team_id,
                'teams': list(dict.fromkeys(r['team_name'] for r in team_rows)),
                'currentTeam': str(team_id) == str(metadata.get('team_id')),
                'minutes': source['minutes'], 'matches': source['matches'], 'roles': source['roles'],
                'benchmarks': collect_benchmarks(source, competition['leagueId'])})
    current_team_id = number(metadata.get('team_id'))
    if include_scopes:
        stints = defaultdict(list)
        for row in all_rows:
            stints[(row['team_id'], row['league_id'])].append(row)
        for key, team_rows in stints.items():
            team_id, _ = key
            source = domestic_stints[key] if key in domestic_stints else aggregate(team_rows)
            add_scope(source, team_rows, team_id)
        scopes.sort(key=lambda scope: -scope['minutes'])
        if current_team_id and any(
            team_id == current_team_id and source and source['minutes'] >= MIN_MINUTES
            for (team_id, _), source in domestic_stints.items()
        ):
            league_name = str(metadata.get('team_current_league_name') or
                              metadata.get('latest_domestic_fixture_league_name') or
                              metadata.get('league_name') or '').strip().lower()
            preferred_scope = latest_domestic_scope(db, int(player_id), int(current_team_id), league_name)
    team_competitions.sort(key=lambda c: (not c['currentTeam'], -c['minutes'], c['leagueId'], c['teamId']))
    # PDF uses only the latest club's domestic stint and its most-played role.
    # League peers remain deduplicated annual league profiles. Replace our own
    # pooled profile with the selected stint so the target is counted once.
    pdf_candidates = []
    for competition in competitions:
        if competition['leagueId'] in uefa_ids:
            continue
        own_rows = [r for r in rows if r['league_id'] == competition['leagueId']
                    and current_team_id and r['team_id'] == int(current_team_id)]
        pdf_source = aggregate(own_rows)
        if not pdf_source or not pdf_source['roles']:
            continue
        primary_role = next(iter(pdf_source['roles']))
        primary_group = ROLE_GROUP.get(primary_role, primary_role)
        pdf_candidates.append({**competition, 'teamId': int(current_team_id),
            'teams': list(dict.fromkeys(r['team_name'] for r in own_rows)),
            'minutes': pdf_source['minutes'], 'matches': pdf_source['matches'],
            'roles': pdf_source['roles'], 'primaryRole': primary_role,
            'benchmarks': collect_benchmarks(pdf_source, competition['leagueId'], [primary_group])})
    pdf_competition = pdf_candidates[0] if len(pdf_candidates) == 1 else None
    if len(pdf_candidates) > 1:
        # Promotion/relegation can leave two leagues for the same latest club.
        # Resolve from current membership metadata, never from minutes alone.
        league_name = str(metadata.get('team_current_league_name') or metadata.get('league_name') or '').strip().casefold()
        matches = [c for c in pdf_candidates if c['leagueName'].strip().casefold() == league_name]
        if len(matches) == 1:
            pdf_competition = matches[0]
    if sources:
        # Commit only the derived benchmark cache in its own short transaction.
        # Never commit or roll back the caller's report/user-data transaction.
        with benchmark_engine.begin() as benchmark_db:
            benchmark_db.execute(text("SELECT public.scoutwise_refresh_report_peers_v1(CAST(:ids AS bigint[]))"),
                                 {'ids': sorted(league_ids)})
            benchmarks = benchmark_db.execute(text("""SELECT public.scoutwise_report_benchmarks_v1(
                :player_id, CAST(:sources AS jsonb))"""),
                {'player_id': int(player_id), 'sources': json.dumps(sources, allow_nan=False)}).scalar_one()
        for key, target in benchmark_targets.items():
            target.update(benchmarks.get(key, {}))
    competitions.sort(key=lambda c: (not c['currentTeam'], -c['minutes'], c['leagueId']))
    return {'version': BENCHMARK_VERSION, 'minimumMinutes': MIN_MINUTES, 'minimumPeers': MIN_PEERS,
            'period': 'annual', 'generatedAt': datetime.now(timezone.utc).isoformat(),
            'competitions': competitions, 'teamCompetitions': team_competitions, 'pdfCompetition': pdf_competition,
            **({'scopes': scopes, 'preferredScope': preferred_scope} if include_scopes else {}),
            'computationMs': round((perf_counter()-start)*1000, 2)}
