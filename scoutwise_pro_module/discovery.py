"""Structured discovery: strict filters -> role percentiles -> deterministic selection."""
from __future__ import annotations
import json
from array import array
from collections.abc import Mapping
import math
import hashlib
import sys
from bisect import bisect_left, bisect_right
from datetime import date
from constants_module.constants import ROLE_SHORT_TO_LONG
from pydantic import BaseModel, Field, ConfigDict, model_validator, field_validator
from fastapi import HTTPException
from player_pool_module.player_pool import DISCOVERY_MIN_MINUTES, search_players, fetch_player_rows_by_ids
from scoutwise_pro_module.team_fit import eligible_roles, number, ROLE_CODES
from scoutwise_pro_module.pro import get_strategy
from scoutwise_pro_module.strategy_priorities import strategy_priorities, formation_priorities, candidate_positions

# Explicit, reviewable feature bundles. Minus-prefixed metrics are lower-is-better.
# Aliases are resolved below and never counted twice.
CATEGORY_DEFINITIONS = [
 ('impact','Hücum katkısı','Attacking contribution',[
  ('creation','Pozisyon yaratma','Chance creation',['Chances Created','Big Chances Created']),
  ('dribbling','Dripling katkısı','Dribbling',['Dribble Attempts','Successful Dribbles','Dribble Accuracy (%)']),
  ('involvement','Oyuna katılım','Involvement',['Touches','Fouls Drawn','Penalties Won'])]),
 ('shooting','Şut','Shooting',[
  ('threat','Şut üretimi ve isabeti','Shot production and accuracy',['Shots Total','Shots On Target','Shots On Target (%)','-Shots Off Target']),
  ('quality','Şut kalitesi','Shot quality',['Expected Goals','Expected Goals On Target','Shot Quality (%)','On-Target Shot Quality (%)']),
  ('finishing','Bitiricilik','Finishing',['Goals','Goal Conversion (%)','On-Target to Goal Conversion (%)','Shooting Performance','-Big Chances Missed']),
  ('penalties','Penaltı bitiriciliği','Penalty finishing',['Penalties Scored','-Penalties Missed'])]),
 ('passing','Pas','Passing',[
  ('connection','Pas bağlantısı ve isabeti','Passing involvement and accuracy',['Passes','Accurate Passes','Accurate Passes (%)']),
  ('creative','Yaratıcı pas ve son bölge bağlantısı','Creative passing and final-third links',['Key Passes','Passes In Final Third','Through Balls','Through Balls Won','Assists','Assist Efficiency (%)']),
  ('long','Uzun pas','Long passing',['Long Balls','Long Balls Won','Long Balls Won (%)']),
  ('crossing','Orta üretimi','Crossing',['Total Crosses','Accurate Crosses','Successful Crosses (%)'])]),
 ('defending','Savunma','Defending',[
  ('recovery','Top kazanma','Ball winning',['Tackles','Tackles Won','Tackles Won (%)','Interceptions','Ball Recovery']),
  ('blocking','Şut engelleme ve uzaklaştırma','Shot blocking and clearances',['Blocked Shots','Clearances','Last Man Tackle','Clearance Offline']),
  ('duels','İkili mücadele','Duels',['Total Duels','Duels Won','Duels Won (%)','-Duels Lost','-Dribbled Past']),
  ('aerial','Hava mücadelesi','Aerial duels',['Aerials','Aerials Won','Aerials Won (%)','-Aerials Lost']),
  ('offsides','Rakibi ofsayta düşürme','Catching opponents offside',['Offsides Provoked'])]),
 ('security','Top güvenliği ve disiplin','Ball security and discipline',[
  ('retention','Topu koruma','Ball retention',['-Possession Lost','-Dispossessed','-Turn Over']),
  ('errors','Kritik hatalardan kaçınma','Avoiding critical errors',['-Error Lead To Shot','-Error Lead To Goal','-Own Goals']),
  ('discipline','Disiplin','Discipline',['-Fouls','-Yellow Cards','-Yellow & Red Cards','-Red Cards','-Penalties Committed','-Offsides'])]),
 ('goalkeeping','Kalecilik','Goalkeeping',[
  ('saves','Şut kurtarma','Shot stopping',['Saves','Saves Insidebox']),
  ('claims','Hava topu müdahalesi','Aerial interventions',['Good High Claim','Punches']),
  ('penalties','Penaltı kurtarma','Penalty saves',['Penalties Saved'])]),
]
BUNDLES = {f'{cat}.{key}': metrics for cat, _, _, groups in CATEGORY_DEFINITIONS for key, _, _, metrics in groups}
CATEGORIES = {cat: [f'{cat}.{key}' for key, _, _, _ in groups] for cat, _, _, groups in CATEGORY_DEFINITIONS}
# These metrics inform final tactical interpretation, without assuming higher/lower is better.
CONTEXT_BUNDLES = {'passing.connection':['Backward Passes'], 'shooting.threat':['Hit Woodwork'], 'goalkeeping.saves':['Goals Conceded']}
CONTEXT_METRICS = {metric for names in CONTEXT_BUNDLES.values() for metric in names}
ALIASES = {'Goals Conceded':['Goalkeeper Goals Conceded','Goals Conceded.1'], 'Blocked Shots':['Shots Blocked'], 'On-Target to Goal Conversion (%)':['On Target Goal Conversion (%)'], 'Successful Crosses (%)':['Accurate Crosses (%)','Successful Crosses Percentage'], 'Accurate Passes (%)':['Accurate Passes Percentage'], 'Tackles Won (%)':['Tacles Won Percentage']}


# Include every ranking, duplicate-selection, diversity and AI evidence input.
# Photos and unused profile fields are fetched only for the final selections.
DISCOVERY_METADATA_FIELDS = sorted({
    'player_id', 'player_name', 'name', 'team_name', 'league_name', 'nationality_name', 'age',
    'position_counts', 'primary_position_code', 'Minutes Played', 'match_count',
    *(metric.lstrip('-') for metrics in BUNDLES.values() for metric in metrics),
    *CONTEXT_METRICS,
    *(alias for aliases in ALIASES.values() for alias in aliases),
})


def discovery_config():
    return {'categories':[{'key':cat,'tr':tr,'en':en,'groups':[{'key':f'{cat}.{key}','tr':gtr,'en':gen,'metrics':[metric.lstrip('-') for metric in metrics], 'contextMetrics':CONTEXT_BUNDLES.get(f'{cat}.{key}',[])} for key,gtr,gen,metrics in groups]} for cat,tr,en,groups in CATEGORY_DEFINITIONS]}


class DiscoveryFilters(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    nationality: list[str] = Field(default_factory=list, max_length=50)
    team: list[str] = Field(default_factory=list, max_length=50)
    league: list[str] = Field(default_factory=list, max_length=50)
    minAge: int | None = Field(default=None, ge=14, le=60)
    maxAge: int | None = Field(default=None, ge=14, le=60)
    contractStatus: str = ''
    loanEndDate: date | None = None
    contractEndDate: date | None = None

    @field_validator('nationality','team','league',mode='before')
    @classmethod
    def selection_list(cls,value):
        if isinstance(value,str): value=[value] if value.strip() else []
        if not isinstance(value,list): raise ValueError('Expected selections')
        result=[]
        for item in value:
            if not isinstance(item,str) or len(item)>150: raise ValueError('Invalid selection')
            item=item.strip()
            if item and item not in result: result.append(item)
        return result

    @model_validator(mode='after')
    def validate_filters(self):
        if self.minAge is not None and self.maxAge is not None and self.minAge > self.maxAge:
            raise ValueError('Invalid age range')
        if self.contractStatus not in ('','loan','permanent'):
            raise ValueError('Invalid contract status')
        if self.contractStatus == 'permanent' and self.loanEndDate:
            raise ValueError('Permanent contract cannot have a loan end filter')
        return self


MAX_DISCOVERY_PLAYERS = 20
DISCOVERY_SHORTLIST_SIZE = 40


class DiscoveryIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    filters: DiscoveryFilters = Field(default_factory=DiscoveryFilters)
    roles: list[str] = Field(default_factory=list, max_length=4)
    weights: dict[str, int] = Field(default_factory=dict)
    useWeights: bool = False
    groupWeights: dict[str, int] = Field(default_factory=dict)
    traits: list[str] = Field(default_factory=list, max_length=5)
    description: str = Field(default='', max_length=3000)
    useStrategy: bool = False
    excludedPlayerKeys: list[str] = Field(default_factory=list, max_length=100000)

    @field_validator('excludedPlayerKeys')
    @classmethod
    def validate_excluded_players(cls, values):
        identities = set()
        for value in values:
            kind, separator, identifier = value.partition(':')
            if not separator or kind not in ('player', 'row') or not identifier.isascii() or not identifier.isdecimal() or int(identifier) <= 0:
                raise ValueError('Invalid excluded player identity')
            identities.add(f'{kind}:{int(identifier)}')
        return sorted(identities)

    @model_validator(mode='after')
    def validate_settings(self):
        if len(set(self.roles)) != len(self.roles) or any(role not in ROLE_CODES for role in self.roles):
            raise ValueError('Choose one to four distinct roles')
        if set(self.weights) - set(CATEGORIES) or set(self.groupWeights) - set(BUNDLES):
            raise ValueError('Unknown weight')
        if any(not 0 <= value <= 100 for value in [*self.weights.values(), *self.groupWeights.values()]):
            raise ValueError('Weights must be between zero and one hundred')
        if self.useWeights and not any(self.weights.get(cat,0)>0 and any(self.groupWeights.get(group,3)>0 for group in groups) for cat,groups in CATEGORIES.items()):
            raise ValueError('At least one active weight is required')
        if self.useWeights and sum(self.weights.values()) != 100:
            raise ValueError('Category shares must total 100')
        if len(set(self.traits)) != len(self.traits) or not set(self.traits) <= BUNDLES.keys():
            raise ValueError('Choose distinct technical traits')
        if self.useWeights and any(not self.weights.get(k.split('.')[0]) or not self.groupWeights.get(k, 3) for k in self.traits):
            raise ValueError('Selected traits must be enabled')
        if not self.traits and not self.roles and not any(self.filters.model_dump().values()) and not self.useStrategy and not self.useWeights:
            raise ValueError('Provide filters, weights or a team strategy')
        return self


def player_metrics(metadata, include_context=False, *, fixed_units=(), minimum_minutes=DISCOVERY_MIN_MINUTES):
    minutes = number(metadata.get('Minutes Played'))
    matches = number(metadata.get('match_count'))
    # Stored player_data action metrics and minutes are per-match averages.
    if not minutes or minutes <= 0 or not matches or round(minutes * matches, 8) < minimum_minutes:
        return {}
    result={}
    names={item.lstrip('-') for bundle in BUNDLES.values() for item in bundle}
    if include_context: names |= CONTEXT_METRICS
    for metric in names:
        value=number(metadata.get(metric))
        if value is None:
            value=next((number(metadata.get(alias)) for alias in ALIASES.get(metric,[]) if number(metadata.get(alias)) is not None),None)
        if value is not None:
            result[metric]=value if '%' in metric or metric in fixed_units else value*90/minutes
    return result


def discovery_roles(metadata):
    names={value.lower():key for key,value in ROLE_SHORT_TO_LONG.items()}
    counts={}
    for name,value in (metadata.get('position_counts') or {}).items():
        code=names.get(str(name).strip().lower(),str(name).strip().upper())
        count=number(value)
        if count is not None: counts[code]=counts.get(code,0)+count
    return eligible_roles({**metadata,'position_counts':counts})


# Fixed-width numeric storage avoids a Python dictionary and boxed float per
# metric per candidate. Missing metrics stay absent to ranking callers.
_METRIC_NAMES = tuple(sorted({name.lstrip('-') for bundle in BUNDLES.values() for name in bundle}))
_METRIC_INDEX = {name: index for index, name in enumerate(_METRIC_NAMES)}
DISCOVERY_METRIC_NAMES = {name: name for name in _METRIC_NAMES}
DISCOVERY_METRIC_NAMES.update({alias: name for name in _METRIC_NAMES for alias in ALIASES.get(name, [])})

class CompactMetrics(Mapping):
    __slots__ = ('values', 'count')

    def __init__(self, metrics):
        self.values = array('d', (metrics.get(name, math.nan) for name in _METRIC_NAMES))
        self.count = len(metrics)

    def __len__(self):
        return self.count

    def __iter__(self):
        return (name for name, value in zip(_METRIC_NAMES, self.values) if not math.isnan(value))

    def __contains__(self, name):
        index = _METRIC_INDEX.get(name)
        return index is not None and not math.isnan(self.values[index])

    def get(self, name, default=None):
        index = _METRIC_INDEX.get(name)
        if index is None:
            return default
        value = self.values[index]
        return default if math.isnan(value) else value

    def __getitem__(self, name):
        value = self.values[_METRIC_INDEX[name]]
        if math.isnan(value):
            raise KeyError(name)
        return value


def candidate_fingerprint(metadata):
    return hashlib.blake2b(json.dumps(metadata, sort_keys=True, separators=(',', ':')).encode(), digest_size=16).digest()


DISCOVERY_PAIRED_ROLES = {'LM': 'LW', 'LW': 'LM', 'RM': 'RW', 'RW': 'RM'}


def discovery_search_roles(selected_roles):
    """Expand same-flank midfield/wing roles before both retrieval and ranking."""
    roles = set(selected_roles)
    return roles | {DISCOVERY_PAIRED_ROLES[role] for role in roles if role in DISCOVERY_PAIRED_ROLES}


def shortlist_players(rows, payload):
    # Distinct real players, deterministic choice of the most complete eligible record.
    players={}
    excluded=set(payload.excludedPlayerKeys)
    search_roles = candidate_positions(payload.roles) or ROLE_CODES
    for row in rows:
        meta=row['content']
        identity=f"player:{meta['player_id']}" if meta.get('player_id') else f"row:{row['id']}"
        if identity in excluded: continue
        meta=row['content']; roles=set(discovery_roles(meta)) & search_roles
        if not roles or not any(str(meta.get(key) or '').strip() for key in ('player_name', 'name')) or not all(str(meta.get(key) or '').strip() for key in ('team_name', 'league_name', 'nationality_name')) or not (number(meta.get('age')) or 0) > 0:
            continue
        metrics=player_metrics(meta)
        if len(metrics) < (15 if 'GK' in roles else 25): continue
        key=str(meta.get('player_id') or row['id'])
        # Keep only fields required for deduplication and diversity. Full evidence
        # is hydrated after the shortlist winners are known.
        candidate={'row':{'id':row['id'],'content':{
            'team_name':sys.intern(str(meta['team_name'])),
            'match_count':number(meta.get('match_count')) or 0,
        }},'roles':roles,'metrics':CompactMetrics(metrics),'fingerprint':candidate_fingerprint(meta)}
        old=players.get(key)
        quality=lambda entry:(len(entry['metrics']),number(entry['row']['content'].get('match_count')) or 0,int(entry['row']['id']))
        if old is None or quality(candidate)>quality(old): players[key]=candidate
    candidates=list(players.values())
    if not payload.useWeights:
        # No hidden technical preferences: favor usable samples, diversify roles/clubs.
        ranked=sorted(candidates,key=lambda entry:(-len(entry['metrics']),-(number(entry['row']['content'].get('match_count')) or 0),int(entry['row']['id'])))
        chosen=[]; remaining=list(ranked); used_roles={}; used_teams={}
        rank_index={int(entry['row']['id']):index for index,entry in enumerate(ranked)}
        while remaining and len(chosen)<DISCOVERY_SHORTLIST_SIZE:
            entry=min(remaining,key=lambda item:(min(used_roles.get(role,0) for role in item['roles']),used_teams.get(item['row']['content'].get('team_name'),0),rank_index[int(item['row']['id'])]))
            role=min(entry['roles'],key=lambda role:(used_roles.get(role,0),role))
            chosen.append({**entry,'matchedRole':role})
            used_roles[role]=used_roles.get(role,0)+1
            team=entry['row']['content'].get('team_name');used_teams[team]=used_teams.get(team,0)+1
            remaining.remove(entry)
        return chosen,len(candidates)
    scores={}
    for role in sorted({role for entry in candidates for role in entry['roles']}):
        cohort=[entry for entry in candidates if role in entry['roles']]
        distributions={name:sorted(entry['metrics'][name] for entry in cohort if name in entry['metrics']) for name in {name for entry in cohort for name in entry['metrics']}}
        for entry in cohort:
            numerator=denominator=covered=total=0.0
            for cat,groups in CATEGORIES.items():
                if (role != "GK" and cat == "goalkeeping") or (role == "GK" and cat not in ("goalkeeping", "passing", "security")):
                    continue
                weight=payload.weights.get(cat,0)
                if not weight:continue
                group_sum=group_weight=0.0
                active=[group for group in groups if payload.groupWeights.get(group,3)>0]
                if not active:continue
                total+=weight
                for group in active:
                    signals=[]
                    for raw in BUNDLES[group]:
                        name=raw.lstrip('-'); value=entry['metrics'].get(name)
                        if value is None:continue
                        values=distributions[name]
                        percentile=(bisect_left(values,value)+bisect_right(values,value))/(2*len(values))
                        signals.append(1-percentile if raw.startswith('-') else percentile)
                    if len(signals) >= max(1, len(BUNDLES[group])/2):
                        gw=payload.groupWeights.get(group,3)
                        group_sum+=sum(signals)/len(signals)*gw;group_weight+=gw
                if group_weight:
                    numerator+=group_sum/group_weight*weight;denominator+=weight
                    covered+=weight*group_weight/sum(payload.groupWeights.get(group,3) for group in active)
            coverage=covered/total if total else 0
            if denominator and coverage>=0.6:
                score=numerator/denominator
                rid=int(entry['row']['id']); previous=scores.get(rid)
                if previous is None or (score,coverage)>(previous['score'],previous['coverage']):
                    scores[rid]={**entry,'score':score,'coverage':coverage,'matchedRole':role}
    ranked=sorted(scores.values(),key=lambda entry:(-entry['score'],-entry['coverage'],int(entry['row']['id'])))
    return ranked[:DISCOVERY_SHORTLIST_SIZE],len(ranked)


def _ranking_settings(user_id, payload, strategy, role=None):
    tactical = strategy_priorities(strategy)
    if strategy and not tactical:
        raise HTTPException(422, 'Select a structured game plan before using this strategy')
    if role and tactical:
        shape = formation_priorities(strategy, role)
        if shape:
            def relevant(key):
                if key.startswith(('passing.', 'security.')):
                    return True
                return key.startswith('goalkeeping.') == (role == 'GK')
            tactical = {k: v for k, v in tactical.items() if relevant(k)}
            total = sum(tactical.values()) or 1
            shape_total = sum(shape.values())
            tactical = {k: 3 * tactical.get(k, 0) / total + shape.get(k, 0) / shape_total
                        for k in tactical.keys() | shape.keys()}
    if tactical and payload.roles == ['GK']:
        tactical = {k: v for k, v in tactical.items()
                    if k.startswith(('goalkeeping.', 'passing.', 'security.'))}
        if not tactical and not payload.traits and not payload.useWeights:
            # No observable goalkeeper indicator for this plan: use the neutral keeper profile.
            tactical = dict.fromkeys(CATEGORIES['goalkeeping'], 1)
    if not tactical and not payload.traits:
        return payload

    # Normalize each source first so more selections cannot crowd out the other source.
    total = sum(tactical.values()) or 1
    share = 0.6 if tactical else 1.0
    levels = {
        key: (share / len(payload.traits) if key in payload.traits else 0)
        + (1 - share if payload.traits else 1) * tactical.get(key, 0) / total
        for key in BUNDLES
    }
    if payload.useWeights:
        # Preserve explicit category shares and exclusions; boost within each category.
        peak = max(levels.values()) or 1
        groups = {k: round(payload.groupWeights.get(k, 3) * 1000 * (1 + v / peak))
                  for k, v in levels.items()}
        weights = payload.weights
    else:
        groups = {k: round(v * 100000) for k, v in levels.items()}
        weights = {cat: sum(groups[k] for k in keys) for cat, keys in CATEGORIES.items()}
    return payload.model_copy(update={'useWeights': True, 'weights': weights, 'groupWeights': groups})


def _rank_precomputed(db, ranking, filters, choices, limit, role_profiles=None, *, evidence_axis=None, above=-1, eligible_ids=None, scope_cache=None):
    """Score global role percentiles, preserving subgroup coverage and role-specific budgets."""
    from sqlalchemy import text
    from player_pool_module.player_pool import PLAYER_IMAGE_JOIN, _player_rows

    params = {'take': limit, 'roles': sorted(candidate_positions(ranking.roles)) or None,
              'excluded': ranking.excludedPlayerKeys or None}
    filtered = any(filters.values()) or any(choices.values()) or bool(ranking.excludedPlayerKeys)
    scope, restrict = '', ''
    if filtered:
        if scope_cache is not None and eligible_ids is not None and evidence_axis and not ranking.excludedPlayerKeys:
            # Squad optimization only. Share row identities within one request,
            # never across exact / age / expiry windows or different users.
            cache_key = json.dumps([filters, choices], sort_keys=True)
            if cache_key not in scope_cache:
                query, bindings = search_players(db, filters, candidate_choices=choices, discovery_scope=True)
                scope_cache[cache_key] = db.execute(text(query), bindings).all()
            allowed = set(eligible_ids)
            pairs = [(rid, pid) for rid, pid in scope_cache[cache_key] if pid in allowed]
            if not pairs:
                return {'players': [], 'shortlistCount': 0, 'eligibleCount': 0, 'hasMore': False}
            params['row_ids'], params['player_ids'] = map(list, zip(*pairs))
            scope = """pool AS MATERIALIZED (
                SELECT * FROM unnest(CAST(:row_ids AS bigint[]), CAST(:player_ids AS bigint[])) AS t(id,pid)
            ),"""
            restrict = "JOIN pool ON pool.pid = s.player_id"
            # Already intersected above. Keep the exact (row, player) check below.
            eligible_ids = None
        else:
            query, bindings = search_players(db, filters, candidate_choices=choices, discovery_scope=True)
            params.update(bindings)
            scope = f"pool AS MATERIALIZED ({query}),"
            restrict = """JOIN pool ON pool.pid = s.player_id
                AND (CAST(:excluded AS text[]) IS NULL OR
                     'player:' || s.player_id::text <> ALL(CAST(:excluded AS text[]))
                     AND 'row:' || pool.id::text <> ALL(CAST(:excluded AS text[])))"""

    # Generate only from the fixed server-side vocabulary. User values are bound parameters.
    categories = []
    profiles = role_profiles or {'default': ranking}
    rows_by_role = {role: {'position_key': role} for role in profiles}
    columns = ['position_key text']

    def coefficient(name, values):
        if not role_profiles:
            params[name] = values['default']
            return ':' + name
        columns.append(name + ' integer')
        for role, value in values.items():
            rows_by_role[role][name] = value
        return 'profile.' + name

    for cat, keys in CATEGORIES.items():
        active = [k for k in keys if any(p.groupWeights.get(k, 3) > 0 for p in profiles.values())]
        if not active or not any(p.weights.get(cat, 0) for p in profiles.values()):
            continue
        weight = coefficient('w_'+cat, {r:p.weights.get(cat,0) for r,p in profiles.items()})
        terms, covered = [], []
        for key in active:
            amount = coefficient(key.replace('.', '_'), {r:p.groupWeights.get(key,3) for r,p in profiles.items()})
            terms.append(f"coalesce((r.stats->>'{key}')::float8,0) * {amount}")
            covered.append(f"CASE WHEN r.stats ? '{key}' THEN {amount} ELSE 0 END")
        budget = coefficient(cat+'_total', {r:sum(p.groupWeights.get(k,3) for k in active)
                                           for r,p in profiles.items()})
        applicable = ("r.role = 'GK'" if cat == 'goalkeeping' else
                      "TRUE" if cat in ('passing', 'security') else "r.role <> 'GK'")
        categories.append(f"({applicable}, {weight}, {budget}, {' + '.join(terms)}, {' + '.join(covered)})")
    join_profiles = ''
    if role_profiles:
        params['profiles'] = json.dumps(list(rows_by_role.values()))
        join_profiles = f"""JOIN jsonb_to_recordset(CAST(:profiles AS jsonb))
                        AS profile({', '.join(columns)}) ON profile.position_key = r.role"""
    if not categories:
        return {'players': [], 'shortlistCount': 0, 'eligibleCount': 0, 'hasMore': False}

    # Apply the role evidence threshold before LIMIT so a lower-ranked exact match
    # cannot be displaced by a near match. Ordinary Discovery keeps its own policy.
    evidence_filter = ""
    if eligible_ids is not None:
        params['eligible_ids'] = eligible_ids
        evidence_filter = "AND s.player_id = ANY(CAST(:eligible_ids AS bigint[]))"
    elif evidence_axis and 'row_ids' not in params:
        params.update(axis=evidence_axis, above=above)
        evidence_filter = "AND round((r.stats->>:axis)::numeric * 100, 1) > :above"
    # With criteria, hydrate only the same row that passed the strict pool filters.
    checked_row = "JOIN pool checked ON checked.id=p.id AND checked.pid=winners.player_id" if filtered and evidence_axis else ""
    # Match the existing expression index on player_data. Hydrate only the winners.
    sql = f"""
        WITH {scope}
        best AS (
          SELECT DISTINCT ON (s.player_id) s.player_id, r.role, v.score, v.coverage
          FROM player_discovery_scores s
          {restrict}
          CROSS JOIN LATERAL jsonb_each(s.roles) AS r(role,stats)
          {join_profiles}
          CROSS JOIN LATERAL (
            SELECT sum(w * numerator / nullif(used,0)) / nullif(sum(w) FILTER (WHERE used>0),0) AS score,
                   sum(w::numeric * used / budget) / nullif(sum(w),0) AS coverage
            FROM (VALUES {', '.join(categories)}) AS g(applicable,w,budget,numerator,used)
            WHERE applicable AND w > 0 AND budget > 0
          ) v
          WHERE s.status='eligible' AND v.coverage >= 0.6 {evidence_filter}
            AND (CAST(:roles AS text[]) IS NULL OR r.role=ANY(CAST(:roles AS text[])))
          ORDER BY s.player_id,v.score DESC,v.coverage DESC,r.role
        ), winners AS MATERIALIZED (
          SELECT *,count(*) OVER () AS total FROM best
          ORDER BY score DESC,coverage DESC,player_id LIMIT :take
        )
        SELECT p.id,p.metadata AS content,epi.image_url,winners.total,winners.score,winners.role,
               scores.roles -> winners.role AS strengths
        FROM winners JOIN player_discovery_scores scores ON scores.player_id=winners.player_id
        JOIN player_data p ON
          CASE WHEN p.metadata->>'player_id' ~ '^[0-9]+([.]0+)?$'
               THEN trunc((p.metadata->>'player_id')::numeric)::text ELSE NULL END = winners.player_id::text
        {checked_row}
        {PLAYER_IMAGE_JOIN}
        ORDER BY winners.score DESC,winners.coverage DESC,winners.player_id
    """
    rows = db.execute(text(sql), params).mappings().all()
    total = int(rows[0]['total']) if rows else 0
    players = _player_rows(rows)
    for player, row in zip(players, rows):
        _add_card(player, row['role'], row['strengths'], row['score'])
        if evidence_axis:
            player['evidence'] = row['strengths']
    return {'players': players, 'shortlistCount': min(total, DISCOVERY_SHORTLIST_SIZE),
            'eligibleCount': total, 'hasMore': False}


# Rare events can rank near the top after a single occurrence.
_EXCLUDED_HIGHLIGHTS = {'defending.offsides', 'shooting.penalties', 'goalkeeping.penalties'}


def _role_highlights(role, strengths):
    from scoutwise_pro_module.similarity_weights import blended_bundles

    weights = blended_bundles({role: 100})
    peak = max(weights.values(), default=1)
    candidates = {
        key: .8 * percentile + .2 * weights.get(key, 0) / peak
        for key, percentile in strengths.items()
        if key in BUNDLES and key not in _EXCLUDED_HIGHLIGHTS and percentile >= .70
    }
    selected = []
    counts = {}
    for key in sorted(candidates, key=lambda k: (-candidates[k], k)):
        category = key.partition('.')[0]
        if counts.get(category, 0) >= 2:
            continue
        selected.append(key)
        counts[category] = counts.get(category, 0) + 1
        if len(selected) == 3:
            break
    return selected


def _add_card(player, role, strengths, score=None):
    meta = player['content']
    minutes = float(meta['Minutes Played']) * float(meta['match_count'])
    top = _role_highlights(role, strengths)
    player['discovery'] = {
        'role': role, 'minutes': round(minutes), 'strengths': top,
        'fit': round(100 * score, 1) if score is not None else None,
    }


_NEARBY = {
    'CB': ('CDM',), 'LB': ('LW','CB'), 'RB': ('RW','CB'),
    'CDM': ('CM','CB'), 'CM': ('CDM','CAM'), 'CAM': ('CM','CF'),
    'LW': ('LB','CAM'), 'RW': ('RB','CAM'), 'CF': ('CAM','LW','RW'),
}


def _discovery_stages(payload):
    from scoutwise_pro_module.strategy_priorities import FAMILY
    yield payload, ()
    values = payload.filters.model_dump(exclude_none=True)
    relaxed = []
    for fields in [('loanEndDate','contractEndDate','contractStatus'), ('team',), ('league',), ('nationality',)]:
        removed = [key for key in fields if values.pop(key, None)]
        if removed:
            relaxed.extend(removed)
            yield payload.model_copy(update={'filters': DiscoveryFilters(**values)}), tuple(relaxed)
    if 'minAge' in values or 'maxAge' in values:
        relaxed.append('age')
        expanded = dict(values)
        if 'minAge' in expanded:
            expanded['minAge'] = max(14, expanded['minAge'] - 2)
        if 'maxAge' in expanded:
            expanded['maxAge'] = min(60, expanded['maxAge'] + 2)
        if expanded != values and (expanded.get('minAge',14),expanded.get('maxAge',60)) != (14,60):
            yield payload.model_copy(update={'filters': DiscoveryFilters(**expanded)}), tuple(relaxed)
        yield payload.model_copy(update={'filters': DiscoveryFilters()}), tuple(relaxed)
    if payload.roles and payload.roles != ['GK']:
        families = {FAMILY[r] for r in payload.roles}
        nearby = {n for family in families for n in _NEARBY.get(family, ())} - families
        relaxed.append('roles')
        for group in (nearby, set(_NEARBY) - families - nearby):
            if group:
                yield payload.model_copy(update={'roles': sorted(group), 'filters': DiscoveryFilters()}), tuple(relaxed)


def discover_players(db,user_id,payload,language):
    remaining = MAX_DISCOVERY_PLAYERS - len(payload.excludedPlayerKeys)
    if remaining <= 0:
        return {'players':[], 'shortlistCount':0, 'eligibleCount':0, 'hasMore':False}
    strategy=''
    if payload.useStrategy:
        strategy=get_strategy(db,user_id).strategy.strip()
        if not strategy:raise HTTPException(status_code=422,detail='Set a team strategy first')
    players, seen = [], set(payload.excludedPlayerKeys)
    eligible = shortlist = 0
    for stage, relaxed in _discovery_stages(payload):
        result = _discover_stage(db, user_id, stage, strategy, remaining)
        eligible = max(eligible, result['eligibleCount'])
        shortlist = max(shortlist, result['shortlistCount'])
        for player in result['players']:
            keys = {f"row:{player['id']}"}
            pid = player['content'].get('player_id')
            if pid:
                keys.add(f"player:{int(pid)}")
            if keys & seen:
                continue
            seen.update(keys)
            if relaxed:
                player['discovery']['relaxedFilters'] = list(relaxed)
            players.append(player)
            if len(players) == remaining:
                break
        if len(players) == remaining:
            break
    # If the chosen metrics have insufficient coverage, never invent a fit.
    if len(players) < remaining and (payload.traits or payload.useWeights or strategy):
        neutral = payload.model_copy(update={
            'weights': {'passing': 50, 'security': 50}, 'groupWeights': {},
            'useWeights': True, 'filters': DiscoveryFilters(),
        })
        alternatives = _rank_precomputed(db, neutral, {}, {}, MAX_DISCOVERY_PLAYERS)
        eligible = max(eligible, alternatives['eligibleCount'])
        for player in alternatives['players']:
            if len(players) == remaining:
                break
            pid = player['content'].get('player_id')
            keys = {f"row:{player['id']}"}
            if pid:
                keys.add(f"player:{int(pid)}")
            if keys & seen:
                continue
            seen.update(keys)
            player['discovery'].update(fit=None, relaxedFilters=['filters','metrics'])
            players.append(player)
    return {'players': players, 'shortlistCount': max(shortlist,len(players)),
            'eligibleCount': max(eligible,len(players)), 'hasMore': False}


def _discover_stage(db, user_id, payload, strategy, remaining):
    ranking = _ranking_settings(user_id, payload, strategy)
    filters=payload.filters.model_dump(mode='json',exclude_none=True)
    choices={key:filters.pop(key,[]) for key in ('nationality','team','league')}
    if ranking.useWeights:
        profiles = None
        if ' formation: ' in strategy:
            roles = candidate_positions(payload.roles) or ROLE_CODES
            profiles = {role: _ranking_settings(user_id, payload, strategy, role) for role in sorted(roles)}
        return _rank_precomputed(db, ranking, filters, choices, remaining, profiles)
    rows=search_players(db,filters,all_matches=True,candidate_roles=sorted(candidate_positions(payload.roles)) or None,candidate_choices=choices,metadata_fields=DISCOVERY_METADATA_FIELDS,batch_size=5000,discovery_metric_names=DISCOVERY_METRIC_NAMES)
    shortlist,count=shortlist_players(rows,ranking)
    del rows
    if not shortlist:return {'players':[],'shortlistCount':0,'eligibleCount':count,'hasMore':False}
    winners = shortlist[:remaining]
    ids = [int(entry['row']['id']) for entry in winners]
    profiles = {int(row['id']): row for row in fetch_player_rows_by_ids(db, ids)}
    for pid, entry in zip(ids, winners):
        full = profiles.get(pid)
        if full is None or candidate_fingerprint({k: v for k, v in full['content'].items()
                                                  if k in DISCOVERY_METADATA_FIELDS}) != entry['fingerprint']:
            raise HTTPException(status_code=409, detail='Player data changed during search. Please retry.')
    # Filter-only searches have no weighted fit. Fetch strengths for just the selected players.
    from sqlalchemy import text
    keys = [int(row['content']['player_id']) for row in profiles.values() if row['content'].get('player_id')]
    scores = dict(db.execute(text('SELECT player_id, roles FROM player_discovery_scores WHERE player_id = ANY(CAST(:ids AS bigint[]))'),
                             {'ids': keys}).all())
    for pid, entry in zip(ids, winners):
        player = profiles[pid]
        role = entry['matchedRole']
        roles = scores.get(int(player['content'].get('player_id') or 0), {})
        _add_card(player, role, roles.get(role, {}))
    return {'players': [profiles[pid] for pid in ids], 'shortlistCount': len(shortlist),
            'eligibleCount': count, 'hasMore': False}
