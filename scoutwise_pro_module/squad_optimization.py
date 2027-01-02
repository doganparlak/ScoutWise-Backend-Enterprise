"""Read-only squad planning. No report generation, provider calls or relaxed searches."""
from collections import defaultdict
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from statistics import mean, pstdev
from threading import Lock
from time import monotonic
import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_module.database import get_db
from api_module.utilities import require_agreement_for_unmetered_action
from standings_module.metrics import VERSION
from standings_module.team_derived import build_team_derived, number, DEFINITIONS
from . import squad_coach
from .discovery import ALIASES, BUNDLES, DiscoveryFilters, DiscoveryIn, _rank_precomputed
from .similarity_roles import PRESETS, distribution
from player_pool_module.player_pool import search_players
from player_pool_module.entity_images import enrich_player_rows
from coach_pool_module.tactics import summarize_details
from .strategy_priorities import FAMILY
from . import squad_decisions as decision

router = APIRouter()


class SquadRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    teamId: int = Field(gt=0, le=2147483647)
    leagueId: int | None = Field(None, gt=0, le=2147483647)
    coach: bool = True
    filters: DiscoveryFilters = Field(default_factory=DiscoveryFilters)

    @model_validator(mode='after')
    def supported(self):
        f = self.filters
        if f.team or (f.loanEndDate and f.contractStatus != 'loan') or (f.contractEndDate and f.contractStatus == 'loan'):
            raise ValueError('Unsupported filter combination')
        return self


# One observation per tactical question; role mappings are hypotheses, not causes.
# Metric, lower preferred, role family, preset, player contribution, comparison axes.
QUESTIONS = (
    ('Opponent Shots Insidebox', True, 'CB', 'stopper', 'Clearances',
     ('defending.blocking', 'defending.aerial', 'defending.duels')),
    ('Opponent Shots Total', True, 'CDM', 'anchor', 'Interceptions',
     ('defending.recovery', 'defending.duels', 'security.retention')),
    ('Shots On Target', False, 'CF', 'runner', 'Shots On Target',
     ('shooting.threat', 'shooting.finishing', 'shooting.quality')),
    ('Key Passes', False, 'CAM', 'ten', 'Key Passes',
     ('passing.creative', 'impact.creation', 'impact.dribbling')),
    ('Accurate Passes (%)', False, 'CM', 'regista', 'Accurate Passes',
     ('passing.connection', 'passing.long', 'security.retention')),
    ('Successful Dribbles', False, 'W', 'winger', 'Successful Dribbles',
     ('impact.dribbling', 'passing.crossing', 'impact.creation')),
)
# Keep the first three dimensions specific to the question, with the remaining
# axes showing broader role trade-offs from the same Discovery percentile source.
SUPPORT = {
    "stopper": ("defending.recovery", "passing.connection", "security.retention"),
    "anchor": ("passing.connection", "defending.aerial", "defending.blocking"),
    "runner": ("impact.creation", "impact.dribbling", "passing.connection"),
    "ten": ("passing.connection", "shooting.threat", "security.retention"),
    "regista": ("passing.creative", "impact.creation", "defending.recovery"),
    "winger": ("shooting.threat", "passing.creative", "security.retention"),
}
BUDGETS = {p['id']: p['budget'] for p in PRESETS}
_cache = {}
_lock = Lock()


def rows(db, sql, **params):
    return db.execute(text(sql), params).mappings().all()


def metric_value(pair, key, metric):
    if metric.startswith('Opponent '):
        other = next(side for tid, side in pair.items() if tid != key)
        values = {**other.get('metrics', {}), **(other.get('opponent_inputs') or {})}
        return number(values.get(metric.removeprefix('Opponent ')))
    return number(pair[key]['metrics'].get(metric))


def recovered(trend, baseline, lower):
    recent = [v for v in trend[-5:] if v is not None]
    if len(trend) <= 5 or len(recent) < 4:
        return False
    return mean(recent) <= baseline if lower else mean(recent) >= baseline


# Wider diagnostic set than the six questions eligible for automatic shortlisting.
# Raw measures use the league UI's canonical grouping. Derived ones carry the
# league engine's explicit category and direction, including neutral profiles.
HIGHER = {
    'Big Chances Created', 'Successful Dribbles', 'Dribble Accuracy (%)', 'Dangerous Attacks',
    'Goals', 'Shots Total', 'Shots On Target', 'Shots Insidebox', 'Shots On Target (%)',
    'Goal Conversion (%)', 'Shot Quality (%)', 'Accurate Passes (%)', 'Long Balls Won (%)',
    'Accurate Passes', 'Key Passes', 'Accurate Crosses', 'Passes In Final Third', 'Assists',
    'Corners', 'Penalties Won', 'Penalties Scored', 'Free Kicks', 'Tackles Won', 'Tackles Won (%)',
    'Duels Won', 'Duels Won (%)', 'Aerials Won (%)', 'Interceptions', 'Ball Recovery', 'Blocked Shots',
    'Expected Goals', 'Expected Goals On Target', 'Expected Assists', 'Non-Penalty Expected Goals',
}
LOWER = {
    'Yellow Cards', 'Red Cards', 'Fouls', 'Offsides', 'Big Chances Missed', 'Possession Lost',
    'Penalties Missed', 'Penalties Committed', 'Goals Conceded', 'Error Lead To Goal', 'Error Lead To Shot',
}


def league_percentile(own, peers, direction):
    """LeagueTeamPresetTable midrank, including the team, rounded half up."""
    if own is None or not peers or direction not in ('lower', 'higher'):
        return None
    weaker = sum(v > own if direction == 'lower' else v < own for v in peers)
    tied = 1 + sum(v == own for v in peers)
    n = 1 + len(peers)
    return (100 * (2 * weaker + tied) + n) // (2 * n)


def team_profile(samples, derived, key):
    result = []
    for metric in sorted(HIGHER | LOWER | set(DEFINITIONS)):
        observations = {}
        category = None
        direction = 'lower' if metric in LOWER else 'higher'
        if metric in DEFINITIONS:
            _, category, direction = DEFINITIONS[metric]
        for tid, games in samples.items():
            if metric in DEFINITIONS:
                record = derived.get(tid, {}).get(metric, {})
                value, n = record.get('perMatch'), record.get('matchesCovered', 0)
            else:
                present = [v for _, pair in games if (v := metric_value(pair, tid, metric)) is not None]
                n = len(present)
                value = mean(present) if n else None
            if n >= max(3, len(games) * .5) and value is not None:
                observations[tid] = (value, n)
        if key not in observations or len(observations) < max(4, len(samples)*.5):
            continue
        own, covered = observations.pop(key)
        peers = [v for v, _ in observations.values()]
        lower = direction == 'lower'
        rank = None if direction == 'neutral' else 1 + sum(v < own if lower else v > own for v in peers)
        spread = pstdev([own, *peers])
        # Compare across unlike units, discount sparse match and league coverage.
        strength = (abs(own-mean(peers))/spread if spread else 0) * covered/len(samples[key]) * (len(peers)+1)/len(samples)
        result.append(dict(group=category, metric=metric, lower=lower, neutral=direction=='neutral',
                           strength=round(strength,4), value=round(own,2), league=round(mean(peers),2),
                           percentile=league_percentile(own, peers, direction),
                           rank=rank, teams=len(peers)+1, covered=covered))
    return result


DEPTH_AXES = {
    'GK': ['goalkeeping.saves', 'goalkeeping.claims', 'passing.long'],
    'CB': ['defending.duels', 'defending.aerial', 'defending.blocking'],
    'LB': ['defending.recovery', 'defending.duels', 'passing.crossing'],
    'RB': ['defending.recovery', 'defending.duels', 'passing.crossing'],
    'CDM': ['defending.recovery', 'defending.duels', 'security.retention'],
    'CM': ['passing.connection', 'passing.creative', 'defending.recovery'],
    'CAM': ['impact.creation', 'passing.creative', 'impact.dribbling'],
    'LW': ['impact.dribbling', 'passing.crossing', 'impact.creation'],
    'RW': ['impact.dribbling', 'passing.crossing', 'impact.creation'],
    'CF': ['shooting.threat', 'shooting.finishing', 'shooting.quality'],
}


def regular(minutes, apps, matches):
    return minutes >= 450 and apps >= matches * .4


DEPTH_GROUPS = ('GK', 'CB', 'LB/RB', 'CDM/CM/CAM', 'LM/RM/LW/RW', 'CF')
DEPTH_GROUP = {code: g for g in DEPTH_GROUPS for code in g.split('/')}


# Only Discovery's eligibility and role membership are reused. Skill values
# come from raw player_data, never from the individual role percentiles.
_POOL_AXES = {group: sorted({axis for family, keys in DEPTH_AXES.items()
                             if DEPTH_GROUP[family] == group for axis in keys}) for group in DEPTH_GROUPS}
for _, _, family, preset, _, axes in QUESTIONS:
    group = DEPTH_GROUP['LW' if family == 'W' else family]
    _POOL_AXES[group] = sorted(set(_POOL_AXES[group]).union(axes, SUPPORT[preset]))
for _group in _POOL_AXES:
    _POOL_AXES[_group] = sorted(set(_POOL_AXES[_group]) | squad_coach.EXTRA_AXES)
_POOL_METRICS = sorted({metric.lstrip('-') for keys in _POOL_AXES.values() for axis in keys
                        for metric in BUNDLES[axis]})
_POOL_FIELDS = ['Minutes Played', *_POOL_METRICS, *(alias for metric in _POOL_METRICS
                                                   for alias in ALIASES.get(metric, []))]
_pool_lock = Lock()
_pool_cache = {}


def raw_groups(records):
    pools = defaultdict(dict)
    for record in records:
        raw = dict(zip(_POOL_FIELDS, record['measurements']))
        minutes = number(raw['Minutes Played'])
        if not minutes or minutes <= 0:
            continue
        stats = {}
        for metric in _POOL_METRICS:
            for name in (metric, *ALIASES.get(metric, [])):
                value = number(raw.get(name))
                if value is not None:
                    stats[metric] = value if '%' in metric else value * 90 / minutes
                    break
        for group in {DEPTH_GROUP[FAMILY[k]] for k in record['codes'] if k in FAMILY}:
            pools[group].setdefault(record['player_id'], stats)
    return pools


MIN_POOL = 10
_scope_cache = {}


def distributions(pools, ids=None):
    result = {}
    for group, players in pools.items():
        members = set(players) if ids is None else set(players).intersection(ids)
        metrics = {m.lstrip('-') for axis in _POOL_AXES[group] for m in BUNDLES[axis]}
        ordered = {m:sorted(players[i][m] for i in members if m in players[i]) for m in metrics}
        result[group] = (players, members, ordered)
    return result


def group_axes(pool, pid, axes):
    if not pool:
        return {}
    players, _, ordered = pool
    stats = players.get(pid, {})
    output = {}
    for axis in axes:
        signals = []
        for raw in BUNDLES[axis]:
            metric = raw.lstrip('-')
            values = ordered.get(metric, [])
            if metric not in stats or len(values) < MIN_POOL:
                continue
            v = stats[metric]
            q = (bisect_left(values,v)+bisect_right(values,v))/(2*len(values))
            signals.append(1-q if raw.startswith('-') else q)
        if len(signals)*2 >= len(BUNDLES[axis]):
            output[axis] = round(sum(signals)*100/len(signals),1)
    return output


def comparison_pools(db, leagues):
    # Keep only one global revision in memory. Never key it by plan filters.
    with _pool_lock:
        revision = db.execute(text("""SELECT snapshot_id FROM player_discovery_scores
            WHERE status='eligible' ORDER BY calculated_at DESC LIMIT 1""")).scalar()
        if revision is None:
            return {}
        if revision not in _pool_cache:
            columns = ','.join(f'"{name}" text' for name in _POOL_FIELDS)
            fields = ','.join(f'm."{name}"' for name in _POOL_FIELDS)
            records = rows(db, f"""
                SELECT d.player_id, ARRAY(SELECT jsonb_object_keys(d.roles)) codes,
                       ARRAY[{fields}] measurements
                FROM player_discovery_scores d JOIN player_data p ON
                  CASE WHEN p.metadata->>'player_id' ~ '^[0-9]+([.]0+)?$'
                       THEN trunc((p.metadata->>'player_id')::numeric)::text END = d.player_id::text
                CROSS JOIN LATERAL jsonb_to_record(p.metadata::jsonb) AS m({columns})
                WHERE d.status='eligible' AND d.snapshot_id=:revision
                ORDER BY d.player_id,p.id DESC
            """,revision=revision)
            scores = raw_groups(records)
            _scope_cache.clear()
            _pool_cache.clear()
            _pool_cache[revision] = scores
        selected = tuple(sorted(set(leagues)))
        key = (revision, selected)
        if key not in _scope_cache:
            ids = None
            if selected:
                query, bindings = search_players(db, {}, candidate_choices={'league':list(selected)}, discovery_scope=True)
                ids = set(db.execute(text(f"SELECT DISTINCT pid FROM ({query}) scope"), bindings).scalars())
            if len(_scope_cache)>=6:
                _scope_cache.pop(next(iter(_scope_cache)))
            _scope_cache[key] = distributions(_pool_cache[revision], ids)
        return _scope_cache[key]


def apply_pools(depth, pools):
    output = []
    for group in depth:
        pool = pools.get(group['role'])
        members = []
        for row in group['regulars']:
            keys = DEPTH_AXES[FAMILY[row['primaryPosition']]]
            members.append(dict(row, axes=group_axes(pool,row['id'],keys)))
        output.append(dict(group, poolSize=len(pool[1]) if pool else 0, regulars=members))
    return output


def squad_depth(squad, contributions, matches):
    groups = {g: dict(role=g, total=0, regulars=[]) for g in DEPTH_GROUPS}
    seen = set()
    for row in squad:
        if row['pid'] in seen:
            continue
        seen.add(row['pid'])
        counts = {k:v for k,v in (row['position_counts'] or row['positions'] or {}).items()
                  if FAMILY.get(k) in DEPTH_GROUP and (number(v) or 0)>0}
        if not counts:
            continue
        played = sorted(counts, key=lambda k: (-float(counts[k]), k))
        main = played[0]
        group = groups[DEPTH_GROUP[FAMILY[main]]]
        group['total'] += 1
        apps = contributions[row['pid']]
        minutes = sum(a['minutes'] for a in apps)
        if not regular(minutes, len(apps), matches):
            continue
        roles = row['roles'] or {}
        code = next((k for k in played if DEPTH_GROUP[FAMILY[k]] == group['role']
                     and evidence(roles.get(k) or {}, {'axes': DEPTH_AXES[FAMILY[k]]})), main)
        stats = roles.get(code) or {}
        family = FAMILY[code]
        profiles = distribution(family, stats)
        group['regulars'].append(dict(name=row['name'], id=row['pid'], position=code, minutes=round(minutes),
                                      primaryPosition=main, played=counts, portrait=row.get('portrait'),
                                      profiles={k:round(v*100,1) for k,v in profiles.items()},
                                      apps=len(apps), axes={}))
    for group in groups.values():
        group['regulars'].sort(key=lambda p: (-p['minutes'], p['id']))
    return list(groups.values())


def priorities(fixtures, key, benchmarks=None):
    derived = build_team_derived(fixtures)['teams']
    samples = defaultdict(list)
    for row in fixtures:
        pair = row['team_contributions']
        for tid in pair:
            samples[tid].append((row, pair))
    profile = team_profile(samples,derived,key)
    grouped = decision.evidence_model(profile)
    if benchmarks is not None:
        benchmarks.extend(profile)
    results = []
    full_back=('Opponent Accurate Crosses',True,'FB','overlap','Accurate Crosses',
               ('defending.recovery','defending.duels','passing.crossing'))
    for default, _, role, preset, action, axes in (*QUESTIONS,full_back):
        signals=grouped[role]
        strength,count=decision.signal(signals)
        if count<2 or strength<=.08:
            continue
        # Choose one observed series for illustration, independently of the
        # full family-weighted decision. Never fabricate missing match rates.
        for row in sorted(signals,key=lambda b:(b['metric']!=default,-b['effect'])):
            if row['effect']<=0 or row['rank']-1 <= (row['teams']-1)/2:
                continue
            metric=row['metric']
            if metric in DEFINITIONS and not (metric.startswith('Opponent ') and '%' not in metric):
                continue
            trend=[metric_value(pair,key,metric) for _,pair in samples[key]]
            if sum(v is not None for v in trend)<max(3,len(trend)*.5):
                continue
            baseline=row['league']
            recent=[v for v in trend[-5:] if v is not None]
            gap=100*abs(row['value']-baseline)/abs(baseline) if baseline else None
            if gap is None: continue
            results.append(dict(recovered=recovered(trend,baseline,row['lower']),metric=metric,lower=row['lower'],
                                role=role,preset=preset,action=action,axes=axes+SUPPORT.get(preset,('passing.creative','passing.connection','impact.dribbling')),seasonSignal=strength,
                                value=row['value'],league=baseline,ahead=row['rank']-1,peers=row['teams']-1,
                                gap=round(gap,1),covered=row['covered'],last=round(mean(recent),2) if recent else None,
                                recentCount=len(recent),trend=trend))
            break
    return results


# Typical occupied slots by unit. Only explicitly supported shapes are used.
SHAPES = {
    '4-1-4-1': (1,2,2,3,2,1), '4-2-3-1': (1,2,2,3,2,1), '4-3-3': (1,2,2,3,2,1),
    '4-4-2': (1,2,2,2,2,2), '4-3-1-2': (1,2,2,4,0,2), '4-1-2-1-2': (1,2,2,4,0,2),
    '3-5-2': (1,3,2,3,0,2), '3-4-3': (1,3,2,2,2,1), '3-4-2-1': (1,3,2,4,0,1),
    '5-3-2': (1,3,2,3,0,2), '5-4-1': (1,3,2,2,2,1), '4-4-1-1': (1,2,2,3,2,1),
}
ROTATION = {
    'GK': ('Saves','shot-stopper','Saves',('goalkeeping.saves','goalkeeping.claims','passing.long')),
    'CB': ('Opponent Shots Insidebox','stopper','Clearances',DEPTH_AXES['CB']),
    'LB/RB': ('Accurate Crosses','overlap','Accurate Crosses',DEPTH_AXES['LB']),
    'CDM/CM/CAM': ('Accurate Passes (%)','regista','Accurate Passes',DEPTH_AXES['CM']),
    'LM/RM/LW/RW': ('Successful Dribbles','winger','Successful Dribbles',DEPTH_AXES['LW']),
    'CF': ('Shots On Target','runner','Shots On Target',DEPTH_AXES['CF']),
}
_POOL_AXES['LB/RB'] = sorted(set(_POOL_AXES['LB/RB']) | {'passing.creative','passing.connection','impact.dribbling'})


def rotation_evidence(squad, contributions, matches, formations):
    units = {g:[] for g in DEPTH_GROUPS}
    # Missing backup minutes are normal for keepers. A GK review requires
    # positive evidence of churn, with no established regular over a long sample.
    keepers = {row['pid'] for row in squad if 'GK' in (row.get('position_counts') or row.get('positions') or {})}
    cover = defaultdict(list)
    for row in {r['pid']:r for r in squad}.values():
        counts = {k:n for k,n in (row['position_counts'] or {}).items() if k in FAMILY and n>0}
        if not counts:
            continue
        code = max(sorted(counts),key=counts.get)
        group = DEPTH_GROUP[FAMILY[code]]
        apps = contributions[row['pid']]
        minutes = round(sum(a['minutes'] for a in apps))
        played = defaultdict(int)
        for k,n in counts.items():
            played[DEPTH_GROUP[FAMILY[k]]] += n
        if minutes:
            units[group].append(dict(id=row['pid'],name=row['name'],code=code,minutes=minutes,
                                     apps=len(apps),uses=played[group],regular=regular(minutes,len(apps),matches)))
        for other,n in played.items():
            if other != group and n>=3 and regular(minutes,len(apps),matches):
                cover[other].append(row['name'])
    result = []
    shapes = [f for f in formations if f in SHAPES]
    for i, (group, members) in enumerate(units.items()):
        slots = sorted(SHAPES[f][i] for f in shapes)
        typical = slots[(len(slots)-1)//2] if slots else 0
        members.sort(key=lambda x:-x['minutes'])
        total = sum(m['minutes'] for m in members)
        regulars = sum(m['regular'] for m in members)
        share = sum(m['minutes'] for m in members[:typical]) / max(total,1)
        uses = sum(m['uses'] for m in members)
        supported = (matches>=8 and len(slots)>=max(6,matches*.6) and typical>0 and
                     uses>=matches*typical*.5 and total>=matches*typical*45)
        # A starting keeper playing every minute is normal. Never infer a GK
        # shortage from playing time alone or the absence of substitute minutes.
        minimum_share = .70 if typical == 1 else .80
        need = supported and group!='GK' and regulars<=typical and share>=minimum_share and not cover[group]
        if group=='GK':
            need = supported and matches>=12 and regulars==0 and len(keepers)>=3 and len(members)>=3 and share<.4
        result.append(dict(group=group,slots=typical,formations=len(slots),uses=uses,share=round(100*share,1),
                           total=total,regulars=regulars,members=members,cover=cover[group],needed=need,supported=supported))
    return result


def rotation_questions(usage, existing, games, key, benchmarks, squad, contributions):
    extra = []
    for unit in usage:
        if not unit['needed']:
            continue
        group = unit['group']
        matched = next((p for p in existing if DEPTH_GROUP[families(p)[0]]==group),None)
        if matched:
            matched['rotation'] = unit
            continue
        metric,preset,action,axes = ROTATION[group]
        role = {'LM/RM/LW/RW':'W','CDM/CM/CAM':'CM'}.get(group,group)
        if group=='LB/RB':
            role = min(('LB','RB'),key=lambda k:sum(m['minutes'] for m in unit['members'] if FAMILY[m['code']]==k))
        trend = [metric_value(g['team_contributions'],key,metric) for g in games]
        bench = next((b for b in benchmarks if b['metric']==metric),None)
        recent = [v for v in trend[-5:] if v is not None]
        support = () if group=='GK' else SUPPORT.get(preset,('passing.creative','passing.connection','impact.dribbling'))
        p = dict(role=role,preset=preset,action=action,rotation=unit,rotationOnly=True,metric=metric,
                 axes=tuple(axes)+support,
                 trend=trend,covered=sum(v is not None for v in trend),recentCount=len(recent),
                 last=round(mean(recent),2) if recent else None,hasBenchmark=bool(bench),
                 league=bench['league'] if bench else None,value=bench['value'] if bench else None,
                 lower=bench['lower'] if bench else False)
        p['players']=role_players(squad,contributions,p)
        extra.append(p)
    return sorted(extra,key=lambda p:(p['rotation']['regulars'], -p['rotation']['share']))


def closest_profile(candidate, references):
    shares = candidate.get('profiles') or {}
    distances = []
    for player in references:
        other = player.get('profiles') or {}
        if shares and shares.keys()==other.keys():
            distances.append((sum(abs(v-other[k]) for k,v in shares.items()),-player['minutes'],player['id']))
    return min(distances)[2] if distances else None


def load_team(db, team, league):
    key = str(team)
    periods = rows(db, """
        SELECT c.league_id,c.season_id,s.league_name,s.season_name,count(*) n,max(c.kickoff_at) latest
        FROM league_match_contributions c
        JOIN league_season_summaries s USING(league_id,season_id)
        WHERE (c.home_team_id=:team OR c.away_team_id=:team)
          AND c.included_in_aggregation AND c.kickoff_at<=now()
          AND c.calculation_version=:version
          AND EXISTS (SELECT 1 FROM player_comp_data d WHERE d.team_id=:team AND d.league_id=c.league_id
                      AND d.league_type='league' AND d.league_sub_type='domestic')
        GROUP BY 1,2,3,4 ORDER BY (c.league_id=:league) DESC NULLS LAST, latest DESC
        """, team=team, league=league, version=VERSION)
    for index, period in enumerate(periods):
        if period['n'] < 3:
            continue
        params = dict(l=period['league_id'], s=period['season_id'], team=team, version=VERSION)
        fixtures = rows(db, """
            SELECT c.fixture_id,c.kickoff_at,c.team_contributions,
                CASE WHEN :team IN (home_team_id,away_team_id) THEN player_contributions END players
            FROM league_match_contributions c JOIN league_season_summaries s USING(league_id,season_id)
            WHERE c.league_id=:l AND c.season_id=:s AND c.included_in_aggregation AND c.kickoff_at<=now()
            AND c.calculation_version=:version ORDER BY c.kickoff_at,c.fixture_id
            """, **params)
        fixtures = [r for r in fixtures if len(r['team_contributions'] or {}) == 2 and
                    all(side.get('metrics') for side in r['team_contributions'].values())]
        games = [r for r in fixtures if key in r['team_contributions']]
        benchmarks = []
        questions = priorities(fixtures, key, benchmarks)
        if len(games) >= 3 and benchmarks:
            break
    else:
        raise HTTPException(404, 'insufficient_matches')

    squad = rows(db, """
        WITH roster AS MATERIALIZED (
          SELECT p.metadata->>'player_name' name,p.metadata->>'position_name' position,
                 p.metadata->'position_counts' positions,(p.metadata->>'player_id')::bigint pid
          FROM player_data p WHERE p.metadata->>'team_id'=CAST(:team AS text)
          AND p.metadata->>'player_id' ~ '^[0-9]+$'
        )
        SELECT r.*,d.roles,ps.position_counts,ps.match_count,im.image_url portrait
        FROM roster r LEFT JOIN player_discovery_scores d ON d.player_id=r.pid AND d.status='eligible'
        LEFT JOIN enterprise_player_portraits im ON im.player_id=r.pid AND im.image_status='available'
        LEFT JOIN player_comp_season_data ps ON ps.player_id=r.pid AND ps.team_id=:team
            AND ps.league_id=:l AND ps.season_id=:s
        """, **params)
    contributions = defaultdict(list)
    for r in games:
        for player in r['players'] or []:
            if str(player.get('teamId')) == key and (number(player.get('minutes')) or 0) > 0 and player.get('playerId'):
                contributions[int(player['playerId'])].append(dict(player,fixture=r['fixture_id']))
    for p in questions:
        if p['role']=='FB':
            # Opponent crosses have no side attribution. Keep both flanks
            # available until actual usage establishes a thinner side.
            p['role']='RB' if sum((r['position_counts'] or {}).get('RB',0) for r in squad)<sum((r['position_counts'] or {}).get('LB',0) for r in squad) else 'LB'
        p['players'] = role_players(squad, contributions, p)
    details = rows(db, """
        SELECT payload FROM enterprise_coach_comparison_cache
        WHERE cache_key=ANY(CAST(:keys AS text[]))
        """,keys=[f"tactics-fixture:3:{g['fixture_id']}" for g in games])
    formations = [f['formation'] for r in details for f in r['payload'].get('formations',[]) if f.get('teamId')==team]
    usage = rotation_evidence(squad,contributions,len(games),formations)
    questions += rotation_questions(usage, questions, games, key, benchmarks, squad, contributions)
    context = decision.match_context(db,games,team)
    for question in questions:
        role = 'FB' if question['role'] in ('LB','RB') else question['role']
        question['signals']=[b for b in benchmarks if b['need']==role]
        if question.get('rotationOnly'):
            score,n=decision.signal(question['signals'])
            if n>=2 and score>.08:
                question['seasonSignal']=score
        decision.absence(question,question['players'],contributions,games)
    balance = []
    for g in games:
        pair = g['team_contributions']
        own = metric_value(pair, key, 'Shots Total')
        against = metric_value(pair, key, 'Opponent Shots Total')
        if own is not None and against is not None:
            balance.append(dict(date=g['kickoff_at'].date().isoformat(), own=own, against=against,
                                opponent=next(v.get('name') for k,v in pair.items() if k != key)))
    shots = build_team_derived(games)['teams'].get(key, {}).get('Opponent Shots Total', {})
    overview = dict(context=context,rotation=usage,opponents=[next(v.get('name') for k,v in g['team_contributions'].items() if k!=key) for g in games],
                    depth=squad_depth(squad, contributions, len(games)), balance=balance, benchmarks=benchmarks, opponentShots=shots.get('perMatch'), team=games[-1]['team_contributions'][key]['name'], league=period['league_name'],
                    season=period['season_name'], fallback=bool(index or league and league != params['l']),
                    matches=len(games), fixtures=len(fixtures), roster=len(squad),
                    dates=[r['kickoff_at'].date().isoformat() for r in games], priorities=questions)
    # Cache compact match facts only; discard the raw player event payload.
    lookup = {r['payload']['id']:r['payload'] for r in details}
    compact = [dict(fixture_id=g['fixture_id'],team_contributions=g['team_contributions'],details=lookup.get(g['fixture_id'])) for g in games]
    return overview, compact, params, [r['pid'] for r in squad]


def role_score(stats, preset):
    score = used = coverage = 0
    for weight, groups in BUDGETS[preset]:
        present = [(stats[k], w) for k, w in groups.items() if number(stats.get(k)) is not None and w]
        budget = sum(w for _, w in present)
        if budget:
            used += weight
            coverage += weight * budget
            score += weight * sum(v*w for v,w in present) / budget
    return round(100 * score / used, 1) if used and coverage >= 6000 else None


def evidence(stats, question):
    return {k: round(100 * stats[k], 1) for k in question['axes'] if number(stats.get(k)) is not None}


def families(p):
    return ['LW', 'RW'] if p['role'] == 'W' else [p['role']]


def role_players(squad, contributions, p):
    result = []
    for row in squad:
        pid = row['pid']
        roles = row['roles'] or {}
        counts = row['position_counts'] or row['positions'] or {}
        # Do not assign all of a regular's minutes to a one-off secondary position.
        dominant = max(counts, key=counts.get) if counts else None
        if dominant and FAMILY.get(dominant) not in families(p):
            continue
        options = [code for code in set(counts) | set(roles) if FAMILY.get(code) in families(p)]
        if not options:
            continue
        code = max(sorted(options), key=lambda c: (c in roles, counts.get(c, 0)))
        stats = roles.get(code) or {}
        apps = contributions[pid]
        minutes = sum(a['minutes'] for a in apps)
        covered = [(v, a['minutes']) for a in apps if p['action'] not in (a.get('unknownMetrics') or [])
                   and (v := number((a.get('metrics') or {}).get(p['action']))) is not None]
        per90 = 90 * sum(v for v,_ in covered) / sum(m for _,m in covered) if covered else None
        result.append(dict(id=pid, name=row['name'], position=code, detail=row['position'], apps=len(apps), minutes=round(minutes),
                           matches=row['match_count'], per90=round(per90, 2) if per90 is not None else None,
                           fit=role_score(stats,p['preset']) if p['axes'][0] in stats else None, axes=evidence(stats,p)))
    return sorted(result, key=lambda r: (-r['minutes'],r['id']))


def coach_context(db, games, params, context=None):
    cached = rows(db, """
        SELECT c.payload->'periods' periods,c.payload->>'latestSpellId' spell,c.through_date,i.coach_name,coalesce(i.custom_image_url,i.image_url) portrait
        FROM enterprise_coach_analysis_cache c LEFT JOIN enterprise_coach_images i USING(coach_id)
        WHERE c.payload->'spells' @> CAST(:active AS jsonb)
        ORDER BY through_date DESC,generated_at DESC LIMIT 1
        """, active=json.dumps([dict(teamId=params['team'], active=True)]))
    if not cached:
        return None
    row = cached[0]
    periods = [p for p in row['periods'] or [] if str(p.get('teamId')) == str(params['team'])
               and p.get('spellId') == row['spell'] and str(p.get('seasonId')) == str(params['s'])
               and str(p.get('leagueId')) == str(params['l'])]
    ids = {int(fid) for p in periods for fid in p.get('fixtureIds', [])}
    key = str(params['team'])
    selected = [g for g in games if g['fixture_id'] in ids]
    if len(selected) < 3:
        return None
    shares = [metric_value(g['team_contributions'],key,'Ball Possession %') for g in selected]
    values = [v for v in shares if v is not None]
    # Historical fixture snapshots are aligned by fixture ID and coach spell.
    # Read their archived details in one batch; never fetch missing fixtures.
    summary = summarize_details([g['details'] for g in selected if g.get('details')],params['team'])
    results = dict(win=0, draw=0, loss=0)
    for game in selected:
        sides = game['team_contributions']
        scored = metric_value(sides, key, 'Goals')
        allowed = metric_value(sides, key, 'Opponent Goals')
        if scored is not None and allowed is not None:
            results['win' if scored > allowed else 'loss' if scored < allowed else 'draw'] += 1
    # A scoreless game may have no Goals metric. Use the coach report's recorded
    # record only when its fixture set and total match this exact selection.
    if len(periods) == 1 and len(ids) == len(selected):
        record = periods[0].get('results') or {}
        if sum(record.get(k, 0) for k in ('wins','draws','losses')) == len(selected):
            results = dict(win=record.get('wins',0), draw=record.get('draws',0), loss=record.get('losses',0))
    styles=squad_coach.styles(selected,params['team'])
    spell_context=(context if context is not None and len(selected)==len(games) else
                   decision.match_context(db,selected,params['team'])) if styles else {}
    return dict(styles=styles,context={k:v for k,v in spell_context.items() if k in ('wide','equalised','lostLead')},
                name=row['coach_name'], portrait=row['portrait'], through=row['through_date'].isoformat(),
                matches=len(selected), possessionTrend=shares, possessionMatches=len(values), results=results,
                possession=round(mean(values),1) if values else None, majority=sum(v>50 for v in values),
                formations=summary['formations'], formationCoverage=summary['formationCoverage'],
                lineupCoverage=summary['lineupCoverage'], roles=summary['roles'])


def representatives(players, matches, axis):
    # Never treat sparse use as poor performance. Only compare regular, scored players.
    reliable = [p for p in players if regular(p['minutes'], p['apps'], matches) and p['fit'] is not None]
    reliable.sort(key=lambda p: (-p['minutes'],p['id']))
    if not reliable:
        return None, None
    main = reliable[0]
    alternatives = [p for p in reliable[1:] if p['fit'] >= main['fit'] + 5
                    and p['axes'].get(axis, -1) > main['axes'].get(axis, 100)]
    return main, max(alternatives, key=lambda p:p['fit'], default=None)


def search_windows(active):
    yield "exact", active
    if "minAge" in active or "maxAge" in active:
        age = active.copy()
        if "minAge" in age:
            age["minAge"] = max(14, age["minAge"] - 1)
        if "maxAge" in age:
            age["maxAge"] = min(60, age["maxAge"] + 1)
        if age != active:
            yield "age", age
    # Always start again from the original criteria. Never combine the two changes.
    for key in ("contractEndDate", "loanEndDate"):
        if key in active:
            cutoff = date.fromisoformat(active[key])
            days = min(90, (date.max - cutoff).days)
            if days:
                yield "date", {**active, key: (cutoff + timedelta(days=days)).isoformat()}


def deviation(meta, filters):
    """Return the actual signed deviation; reject missing or doubly relaxed values."""
    age = number(meta.get("age"))
    if (filters.minAge or filters.maxAge) and age is None:
        return None
    years = 0
    if filters.minAge and age < filters.minAge:
        years = age - filters.minAge
    if filters.maxAge and age > filters.maxAge:
        years = age - filters.maxAge
    cutoff = filters.loanEndDate or filters.contractEndDate
    days = 0
    if cutoff:
        key = "loan_end_date" if filters.loanEndDate else "contract_end_date"
        try:
            days = max(0, (date.fromisoformat(str(meta.get(key))[:10]) - cutoff).days)
        except ValueError:
            return None
    if abs(years) > 1 or days > 90 or (years and days):
        return None
    if years:
        return dict(kind="age", amount=years)
    if days:
        return dict(kind="date", amount=days)
    return dict(kind="exact", amount=0)


def complete_shortlists(db, result, params, own, pools, request, scope_cache=None):
    # Batch only unseen players for roles still short after the fit check.
    pending = [(p, set(), p['candidates']) for p in result['priorities'] if p['candidates']]
    for p, _, _ in pending:
        p['candidates'] = []
    while pending:
        batch = [dict(p, candidates=players) for p, _, players in pending]
        decision.order_candidates(db, dict(result, priorities=batch), params, own, pools)
        remaining = []
        for (p, seen, players), scored in zip(pending, batch):
            p['candidates'] = decision.rank_eligible(p['candidates'] + scored['candidates'])
            if len(p['candidates']) == 10 or len(players) < 10:
                continue
            seen.update(c['id'] for c in players)
            more = shortlist(db, p, request.filters, request.teamId, own, p['primary'],
                             pools[p['comparisonGroup']], excluded=seen, scope_cache=scope_cache)
            if more:
                for candidate in more:
                    candidate['nearestId'] = closest_profile(candidate, p['references'])
                remaining.append((p, seen, more))
        pending = remaining


def shortlist(db, p, filters, team, own, primary, pool=None, *, excluded=(), scope_cache=None):
    weights, groups = {}, {}
    for weight, group in BUDGETS[p['preset']]:
        weights[next(iter(group)).split('.')[0]] = weight
        groups.update(group)
    ranking = DiscoveryIn(roles=families(p), weights=weights, groupWeights=groups, useWeights=True)
    active = filters.model_dump(mode='json', exclude_none=True)
    choices = {k: active.pop(k, []) for k in ('nationality','team','league')}
    result, seen = [], set(own).union(excluded)
    axis = p['axes'][0]
    eligible = None
    if pool is not None:
        eligible = [pid for pid in pool[1] if pid not in seen and axis in group_axes(pool,pid,[axis])]
        if not eligible:
            return []
    for stage, window in search_windows(active):
        ranked = _rank_precomputed(db, ranking, window, choices, max(24, 18+len(own)),
                                   evidence_axis=axis, eligible_ids=eligible, scope_cache=scope_cache)
        for player in ranked['players']:
            m, card = player['content'], player['discovery']
            pid = int(float(m['player_id']))
            if pid in seen or not number(m.get('team_id')) or number(m['team_id']) == team:
                continue
            measured = group_axes(pool,pid,p['axes']) if pool is not None else evidence(player['evidence'],p)
            if axis not in measured:
                continue
            difference = deviation(m, filters)
            if difference is None or difference['kind'] != stage:
                continue
            seen.add(pid)
            shares = distribution(FAMILY[card['role']], player['evidence'])
            result.append(dict(portrait=m.get('image_url'), teamId=number(m.get('team_id')),
                               leagueId=number(m.get('league_id')), profiles={k:round(v*100,1) for k,v in shares.items()},
                               deviation=difference, id=pid, name=m['player_name'], team=m.get('team_name'), league=m.get('league_name'), nationality=m.get('nationality_name'),
                               loan=m.get('is_on_loan'), contractEnd=m.get('contract_end_date'), loanEnd=m.get('loan_end_date'),
                               age=number(m.get('age')), minutes=card['minutes'], position=card['role'], fit=card['fit'],
                               axes=measured))
            if len(result) == 18:
                return result
        if len(result)>=10:
            break
    return result


# Extra display-only dimensions use the same normalized cohort as the
# original six. Compute after ordering so they never enter the scoring model.
DISPLAY_SUPPORT = {
    'CF': ('defending.aerial','security.retention','passing.creative'),
    'CB': ('passing.long','passing.creative'),
    'LB/RB': ('security.retention','defending.aerial','passing.long'),
    'CDM/CM/CAM': ('defending.duels','impact.dribbling','shooting.threat','passing.crossing'),
    'LM/RM/LW/RW': ('passing.connection','shooting.finishing','passing.long'),
    'GK': ('passing.connection','security.retention'),
}


def add_display_support(item,pool):
    if not pool or not item['references']:
        return
    keys=[k for k in DISPLAY_SUPPORT[item['comparisonGroup']] if k not in item['axes']]
    raw,members,ordered=pool
    extra={m.lstrip('-') for k in keys for m in BUNDLES[k]}-ordered.keys()
    more={m:sorted(raw[i][m] for i in members if m in raw[i]) for m in extra}
    comparison=(raw,members,{**ordered,**more})
    for row in [*item['references'],*item['candidates']]:
        row['displayAxes']=group_axes(comparison,row['id'],keys)
    item['displayAverage']={k:round(mean(values),1) for k in keys
                            if (values:=[ref['displayAxes'][k] for ref in item['references'] if k in ref['displayAxes']])}


def analyze(db, request):
    cache_key = (request.teamId, request.leagueId)
    with _lock:
        cached = _cache.get(cache_key)
    if not cached or monotonic() - cached[0] > 600:
        data = load_team(db, *cache_key)
        with _lock:
            if len(_cache) >= 24:
                _cache.pop(next(iter(_cache)))
            _cache[cache_key] = (monotonic(), data)
    else:
        data = cached[1]
    overview, games, params, own = data
    coach = coach_context(db,games,params,overview["context"]) if request.coach else None
    scope_cache = {}
    pools = comparison_pools(db,request.filters.league)
    result = dict(overview, coach=coach, priorities=[], comparisonLeagues=request.filters.league,
                  minimumPool=MIN_POOL,depth=apply_pools(overview['depth'],pools))
    for p in overview['priorities']:
        group = DEPTH_GROUP[families(p)[0]]
        pool = pools.get(group)
        players = [dict(row,axes=group_axes(pool,row['id'],p['axes'])) for row in p['players']]
        p = dict(p,players=players,comparisonGroup=group,poolSize=len(pool[1]) if pool else 0)
        primary, alternative = representatives([row for row in players if p['axes'][0] in row['axes']],overview['matches'],p['axes'][0])
        candidates = shortlist(db, p, request.filters, request.teamId, own, primary,pool, scope_cache=scope_cache) if pool else []
        unit = next(g for g in result['depth'] if g['role']==group)
        refs = [dict(row,axes=group_axes(pool,row['id'],p['axes'])) for row in unit['regulars']]
        refs = [ref for ref in refs if ref['axes']]
        averages = {axis:round(mean(values),1) for axis in p['axes']
                    if (values:=[ref['axes'][axis] for ref in refs if axis in ref['axes']])}
        for candidate in candidates:
            candidate['nearestId'] = closest_profile(candidate,refs)
        result['priorities'].append(dict(p,primary=primary,alternative=alternative,candidates=candidates,
                                         references=refs,average=averages))
    for item in result['priorities']:
        plan=squad_coach.role_plan(item,coach,SHAPES,DEPTH_GROUPS)
        if plan:
            item['coachPlan']=plan
            pool=pools.get(item['comparisonGroup'])
            measures=[group_axes(pool,row['id'],plan['weights']) for row in item['references']]
            plan['average']={k:round(mean(values),1) for k in plan['weights']
                             if (values:=[m[k] for m in measures if k in m])}
        decision.priority_score(item,overview['context'],coach)
    result['priorities'].sort(key=lambda item:-item['priorityScore'])
    complete_shortlists(db, result, params, own, pools, request, scope_cache)
    for item in result['priorities']:
        add_display_support(item,pools.get(item['comparisonGroup']))
    candidates = [c for item in result['priorities'] for c in item['candidates']]
    if candidates:
        enriched = enrich_player_rows(db, [dict(content=dict(player_id=c['id'],team_id=c['teamId'],
            team_name=c['team'], league_id=c['leagueId'], league_name=c['league'])) for c in candidates])
        for candidate, item in zip(candidates, enriched):
            candidate.update(crest=item['content'].get('team_logo_url'), badge=item['content'].get('league_logo_url'))
    return result


@router.post('/squad-optimization')
def optimize(payload: SquadRequest, user_id: str = Depends(require_agreement_for_unmetered_action),
             db: Session = Depends(get_db)):
    verified = db.execute(text('SELECT is_email_verified FROM enterprise_users WHERE id=:uid'),
                          {'uid':user_id}).scalar_one_or_none()
    if verified is not True:
        raise HTTPException(403, 'Verified account required')
    return analyze(db, payload)
