"""Read-only evidence for squad needs and player ordering. No narrative reports."""
from collections import defaultdict
from statistics import mean
from fastapi import HTTPException
from sqlalchemy import text
from coach_pool_module.momentum import paired_pressure
from report_module.percentiles import rank, MIN_PEERS
from report_module.position_groups import ROLE_GROUP
from .competition_profile import competition_profile
from .league_fit_verdict import weighted_percentile_verdict, profile_metrics, NEGATIVE
from .team_fit import eligible_roles, competition_candidate_metrics, select_team_peers, comparable_peer_metrics
from .discovery import BUNDLES

# Each signal belongs to one family. A family gets a single budget, shared
# across related volume/rate metrics; derived restatements remain context.
FAMILIES = {
    'cross':('W',1.2,['Accurate Crosses','Unsuccessful Crosses']),
    'carry':('W',1,['Successful Dribbles','Dribble Accuracy (%)']),
    'wide':('W',.55,['Dangerous Attacks','Corners']),
    'box':('CF',1,['Shots Insidebox','Inside-box Shot Share (%)']),
    'finish':('CF',1.2,['Goals','Big Chances Missed','Goal Conversion (%)','Offsides']),
    'shots':('CF',1,['Shots On Target','Shots Total','Shots On Target (%)','Expected Goals','Expected Goals On Target']),
    'creation':('CAM',1.1,['Key Passes','Assists','Expected Assists']),
    'chances':('CAM',1,['Big Chances Created','Through Balls Per 100 Passes']),
    'passing':('CM',1,['Accurate Passes (%)','Accurate Passes','Passes In Final Third']),
    'range':('CM',1,['Long Balls Won (%)','Possession Lost']),
    'recovery':('CDM',1,['Interceptions','Ball Recovery','Tackles Won (%)','Tackles Won']),
    'discipline':('CDM',.5,['Fouls','Yellow Cards','Red Cards']),
    'pressure':('CDM',1,['Opponent Attacks','Opponent Dangerous Attacks','Opponent Shots Total','Opponent Key Passes']),
    'duel':('CB',.85,['Duels Won','Duels Won (%)','Aerials Won (%)']),
    'danger':('CB',1.1,['Opponent Big Chances Created','Opponent Shots Insidebox','Opponent Inside-box Shot Share (%)','Expected Goals Against (xGA)']),
    'exposure':('CB',1,['Opponent Shots On Target','Opponent Shots On Target (%)','Error Lead To Shot','Error Lead To Goal']),
    'flank':('FB',1,['Opponent Accurate Crosses','Opponent Accurate Crosses (%)','Opponent Total Crosses']),
    'contain':('FB',.85,['Opponent Dribble Accuracy (%)','Opponent Successful Dribbles','Opponent Corners']),
}


def evidence_model(benchmarks):
    index = {b['metric']:b for b in benchmarks}
    for b in benchmarks:
        b.update(effect=0,weight=0,need=None,family='context')
    groups = defaultdict(list)
    for family,(role,budget,names) in FAMILIES.items():
        active = [index[k] for k in names if k in index and not index[k]['neutral']]
        for b in active:
            weight = budget/len(active)
            sign = (1 if b['lower'] else -1)*(b['value']-b['league'])
            effect = weight*min(2,b['strength'])*(1 if sign>0 else -1 if sign<0 else 0)
            # Ignore small gaps symmetrically, before counting evidence families.
            if b['strength'] < .2:
                effect = 0
            b.update(weight=round(weight,3),effect=round(effect,4),need=role,family=family)
            groups[role].append(b)
    return groups


def signal(rows):
    by_family=defaultdict(float)
    for row in rows:
        by_family[row['family']]+=row['effect']
    # One family alone cannot initiate a performance recommendation.
    return sum(max(-.6,v) for v in by_family.values()),sum(v>.04 for v in by_family.values())


def regional_splits(grids):
    # Compare a single cell with the mean of the two other equal-area cells.
    # Counts describe both teams together, never possession or player actions.
    result = {}
    for name, cell, peers in (
        ('defence',3,(0,6)), ('middle',4,(1,7)), ('attack',5,(2,8)),
        ('left',1,(0,2)), ('right',7,(6,8)),
    ):
        pairs = [(g[cell], sum(g[i] for i in peers)) for g in grids]
        count = sum(n for n,_ in pairs)
        total = sum(n+other for n,other in pairs)
        if not total:
            continue
        eligible = [(n,other) for n,other in pairs if n+other >= 30]
        direction = 3*count-total
        repeat = sum((2*n-other)*direction>0 for n,other in eligible)
        result[name] = dict(cell=cell+1,count=count,total=total,repeat=repeat,
                            matches=len(eligible),above=direction>0,
                            recurring=(abs(direction)*100 >= 6*total and len(eligible)>=5
                                       and len(eligible)*2>=len(grids) and repeat*5>=3*len(eligible)))
    return result


def match_context(db,games,team):
    keys = [f'{kind}-fixture:1:{g["fixture_id"]}' for kind in ('regional','momentum','score-flow') for g in games]
    data = dict(db.execute(text("""SELECT cache_key,payload FROM enterprise_coach_comparison_cache
        WHERE cache_key=ANY(CAST(:keys AS text[]))"""),dict(keys=keys)).all())
    samples=defaultdict(list)
    counts = [0] * 9
    grids = []
    for g in games:
        fid=g['fixture_id']
        def fixture(kind):
            return data.get(f'{kind}-fixture:1:{fid}') or {}
        def location(f):
            return next(((p.get('meta') or {}).get('location') for p in f.get('participants',[]) if p.get('id')==team),None)
        regional=fixture('regional')
        side=location(regional)
        grid=(regional.get('counts') or {}).get('overall') or []
        if side in ('home','away') and len(grid)==9 and sum(grid)>0:
            if side=='away':
                grid=grid[::-1]
            # Team Analysis pools locations, after rotating away grids 180 degrees.
            grids.append(grid)
            for index, count in enumerate(grid):
                counts[index] += count
        opponent=next(int(t) for t in g['team_contributions'] if int(t)!=team)
        timeline=fixture('score-flow')
        side=location(timeline)
        line=timeline.get('timeline')
        if side not in ('home','away') or not line:
            continue
        # Only the independent score-state comparison needs paired pressure.
        pressure=paired_pressure(fixture('momentum'),team,opponent) if line['goals'] else {}
        before,after=[],[]
        for minute,value in pressure.items():
            if minute<1 or minute>75 or any(g['minute']==minute for g in line['goals']):
                continue
            prior=[g for g in line['goals'] if g['minute']<minute]
            if not prior: continue
            goal=prior[-1]
            margin=(goal['home']-goal['away'])*(1 if side=='home' else -1)
            if margin>0: before.append(100*(int(value<0)+.5*int(value==0)))
            if margin<0: after.append(100*(int(value>0)+.5*int(value==0)))
        if len(before)>=10: samples['aheadPressure'].append(mean(before))
        if len(after)>=10: samples['behindPressure'].append(mean(after))
        states=set()
        previous=0
        for goal in line['goals']:
            score=(goal['home']-goal['away'])*(1 if side=='home' else -1)
            if score>0: states.add('ahead')
            if score<0: states.add('behind')
            if previous>0 and score==0: states.add('lost')
            if previous<0 and score==0: states.add('caught')
            previous=score
        if 'ahead' in states: samples['lostLead'].append(100*int('lost' in states))
        if 'behind' in states: samples['equalised'].append(100*int('caught' in states))
    result = {k:dict(value=round(mean(v),2),matches=len(v)) for k,v in samples.items() if len(v)>=3}
    if len(grids) >= 3:
        total = sum(counts)
        channels = [sum(counts[i:i+3]) for i in (0,3,6)]
        thirds = [sum(counts[i::3]) for i in range(3)]
        result['wide'] = dict(matches=len(grids), splits=regional_splits(grids), total=total, channels=channels, thirds=thirds,
                              value=round(100*(channels[0]+channels[2])/total,2),
                              zones=[100*n/total for n in counts])
    return result


def priority_score(p,context,coach):
    parts={}
    def effect(name,amount):
        parts[name]=round(amount,4)
    if 'seasonSignal' in p:
        effect('season',p['seasonSignal'])
        if (not p.get('rotationOnly') and p.get('recentCount',0)>=4
                and len(p['trend'])>5 and p.get('league') and p.get('last') is not None):
            gap=(p['last']/p['league']-1)*(1 if p['lower'] else -1)
            # Recovery is measured against the season gap, not just a
            # marginal crossing of the league mean.
            change=abs(p['last']-p['value'])/abs(p['league'])
            if p.get('recovered') and change>=.02:
                effect('recent',-.45*p['seasonSignal'])
            elif not p.get('recovered') and gap>=.02:
                effect('recent',min(.2,gap))
    if p.get('rotation'):
        u=p['rotation']
        effect('rotation',.55+u['share']/200+max(0,u['slots']-u['regulars'])*.15)
    # Archived pressure is minute-level, whereas role actions are full-match
    # aggregates. No matched exposure or directional role effect can be inferred.
    # Shape already informs rotation. Possession, score state, player presence
    # and regional shares are descriptive, not independent evidence of a gap.
    if coach and p.get('coachPlan'):
        effect('coachProfile',sum(parts.values())*(p['coachPlan']['multiplier']-1))
    p.update(impacts=parts,priorityScore=round(sum(parts.values()),4))


def absence(p,players,contributions,games):
    results=[]
    for row in players:
        played={a['fixture'] for a in contributions[row['id']]}
        if row['minutes']<450 or len(played)<len(games)*.4:
            continue
        with_player,without=[],[]
        for game,value in zip(games,p['trend']):
            if value is not None:
                (with_player if game['fixture_id'] in played else without).append(value)
        if min(len(with_player),len(without))<4 or not p.get('league'):
            continue
        a,b=mean(with_player),mean(without)
        difference=(a-b)*(-1 if p['lower'] else 1)/abs(p['league'])
        results.append(dict(name=row['name'],present=round(a,2),absent=round(b,2),gamesIn=len(with_player),
                            gamesOut=len(without),effect=round(max(-.15,min(.15,difference*.35)),4)))
    if results:
        p['absence']=dict(players=results,effect=mean(r['effect'] for r in results))


def fit_score(stats,peers,roles,minimum):
    if len(peers)<minimum:
        return None
    try:
        return round(weighted_percentile_verdict(stats,peers,roles,minimum_peers=minimum)['score'],1)
    except HTTPException as exc:
        if exc.status_code!=422:
            raise
        return None


def season_count(row):
    """Verify a club snapshot independently of the live fixture cutoff."""
    keepers, captains = row['keeper_minutes'], row['captains']
    maximum = row['max_apps'] or 0
    if keepers and captains and abs(keepers-90*round(captains))<=.01 and abs(captains-round(captains))<=.001:
        games = round(captains)
        if games >= max(1,maximum):
            return games, 'club'
    # GK substitutions, missing armbands and captain changes can distort one
    # counter. Never infer games from total minutes alone. Require full samples,
    # a second counter and at most a quarter-match discrepancy across the XI.
    if row.get('missing_minutes',True) or not row.get('team_minutes'):
        return None
    games = round(row['team_minutes']/990)
    if games < max(1,maximum) or abs(row['team_minutes']-990*games)>247.5:
        return None
    if keepers and abs(keepers-90*games)<=2:
        return games, 'keeperTotal'
    if maximum==games and captains and abs(captains-games)<=.001:
        return games, 'appearances'
    return None


def club_matches(row):
    fixtures=row['fixtures']
    snapshot=season_count(row)
    if not fixtures:
        return snapshot
    if (row['max_apps'] or 0)>fixtures or (snapshot and snapshot[0]>fixtures):
        return None
    if snapshot and snapshot[0]<fixtures:
        return (fixtures,'archive') if row.get('lineups') else None
    if (row['keeper_minutes'] or 0)>fixtures*90+5 or (row['captains'] or 0)>fixtures:
        # Conflicting counters require actual match-by-match verification.
        return (fixtures,'archive') if row.get('lineups') else None
    return fixtures, 'fixtures'


def verified_archive(club, pid, apps, minutes):
    games=club['lineups']
    if len(games)!=club['fixtures'] or len({g[0] for g in games})!=len(games):
        return None
    snapshot=season_count(club)
    cutoff=snapshot[0] if snapshot else len(games)
    played=[]
    for _,entries in games:
        if not entries or not 11<=len(entries)<=20:
            return None
        totals={}
        seen=set()
        for player,m in entries:
            if not str(player).isdigit() or int(player) in seen:
                return None
            player=int(player)
            seen.add(player)
            if m is None:
                # Missing minutes for this candidate are never absence. An
                # unrelated incomplete line supplies no minutes or coverage.
                if player==pid:
                    return None
                continue
            try:
                value=float(m)
            except (ValueError,TypeError):
                return None
            if not 0<value<=90:
                return None
            totals[player]=value
        if len(totals)<11 or not 900<=sum(totals.values())<=1040:
            return None
        played.append(totals.get(pid,0))
    # Match the player's original season line to the chronological prefix
    # before using the newer full fixture set. Never add two overlapping feeds.
    if sum(m>0 for m in played[:cutoff])!=apps or abs(sum(played[:cutoff])-minutes)>1:
        return None
    return sum(m>0 for m in played),round(sum(played))


def load_conflicts(db,coverage):
    keys=[k for k,v in coverage.items() if v['fixtures'] and not club_matches(v)
          and v['fixtures']>=(v['max_apps'] or 0)]
    if not keys:
        return
    leagues,seasons,teams=map(list,zip(*keys))
    for row in db.execute(text("""WITH clubs AS (
        SELECT * FROM unnest(CAST(:leagues AS bigint[]),CAST(:seasons AS bigint[]),CAST(:teams AS bigint[]))
        AS c(league_id,season_id,team_id))
        SELECT c.*,f.fixture_id,
          (SELECT jsonb_agg(jsonb_build_array(p->>'playerId',p->>'minutes'))
           FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.player_contributions)='array'
                 THEN f.player_contributions ELSE '[]'::jsonb END) p
           WHERE p->>'teamId'=c.team_id::text AND
              CASE WHEN p->>'minutes' ~ '^[0-9]+([.][0-9]+)?$' THEN (p->>'minutes')::float>0 ELSE true END) entries
        FROM clubs c JOIN league_match_contributions f ON f.league_id=c.league_id
          AND f.season_id=c.season_id AND c.team_id IN (f.home_team_id,f.away_team_id)
        WHERE f.included_in_aggregation AND f.kickoff_at<=now()
        ORDER BY f.kickoff_at,f.fixture_id"""),dict(leagues=leagues,seasons=seasons,teams=teams)).mappings():
        club=coverage[row['league_id'],row['season_id'],row['team_id']]
        club.setdefault('lineups',[]).append((row['fixture_id'],row['entries']))


def continuity(candidate, sources, history, coverage):
    # A transfer must not import appearances or minutes from a different club.
    current = [r for lid,rows in sources for r in rows if r['team_id']==candidate['teamId']
               and (not candidate.get('leagueId') or candidate['leagueId']==lid)]
    if not candidate.get('leagueId') and candidate.get('league'):
        named=[r for r in current if (r.get('league_name') or '').strip().casefold()==candidate['league'].strip().casefold()]
        if named:
            current=named
    if len(current)!=1:
        return {}
    snapshot=current[0]
    def key(h):
        return h['league_id'],h['season_id'],h['team_id']
    periods={key(h):h for h in history if h['year']}
    local=[h for h in periods.values() if h['team_id']==snapshot['team_id'] and h['league_id']==snapshot['league_id']]
    if not local:
        return {}
    year=max(h['year'] for h in local)
    latest=[h for h in local if h['year']==year]
    if len(latest)!=1:
        return {}
    h=latest[0]
    # player_comp_data identifies the club/league but can span seasons.
    # Only season-specific rows supply appearances and minutes.
    if year != coverage.get(key(h),{}).get('current_year'):
        return {}

    # After promotion/relegation a generic card may still show the former
    # league. Resolve only with a single club stint and an exact season line.
    league=snapshot.get('league_name')
    changed=league and candidate.get('league') and league.casefold()!=candidate['league'].casefold()
    if changed:
        same_year={r['league_id'] for r in periods.values()
                   if r['team_id']==snapshot['team_id'] and r['year']==year}
        minutes=(snapshot.get('stats') or {}).get('minutes_played')
        if (len(same_year)!=1 or snapshot.get('match_count')!=h['match_count'] or
                minutes is None or h['minutes'] is None or abs(float(minutes)-float(h['minutes']))>.001):
            return {}

    def measure(record):
        club=coverage.get(key(record))
        apps=record['match_count']
        if not club or not apps or apps<1 or record['minutes'] is None or record['samples']!=apps:
            return None
        verified=club_matches(club)
        if not verified:
            return None
        games,source=verified
        minutes=round(float(record['minutes'])*apps)
        if source=='archive':
            verified_line=verified_archive(club,record['player_id'],apps,minutes)
            if not verified_line:
                return None
            apps,minutes=verified_line
        if apps>games or minutes<0 or minutes>apps*90:
            return None
        value=50*(apps/games+minutes/(90*games))
        return value,dict(season=record['season_name'],appearances=apps,games=games,minutes=minutes,
                          possible=90*games,source=source)
    now=measure(h)
    if not now:
        return {}
    value,details=now
    if changed:
        details['league']=league
    # Use only the immediately preceding cohort. Ambiguous or split seasons
    # cannot provide an unambiguous prior denominator; retain full current weight.
    prior=[r for r in periods.values() if r['year']==year-1]
    previous=measure(prior[0]) if len(prior)==1 else None
    if previous:
        details.update(previousSeason=prior[0]['season_name'],previousScore=round(previous[0],2))
        value=.9*value+.1*previous[0]
    return dict(continuity=round(value,2),continuityDetail=details)


def season_evidence(db,ids):
    history=defaultdict(list)
    for row in db.execute(text("""SELECT player_id,league_id,season_id,season_name,team_id,match_count,
        substring(season_name from '[0-9]{4}')::int AS year,
        stats->>'minutes_played' minutes,(stat_counts->>'minutes_played')::int samples
        FROM player_comp_season_data WHERE player_id=ANY(CAST(:ids AS bigint[]))
        AND league_type='league' AND league_sub_type='domestic'"""),dict(ids=ids)).mappings():
        history[row['player_id']].append(row)
    keys=set()
    for rows in history.values():
        newest=max((r['year'] or 0 for r in rows),default=0)
        keys.update((r['league_id'],r['season_id'],r['team_id']) for r in rows if (r['year'] or 0)>=newest-1)
    if not keys:
        return history,{}
    leagues,seasons,teams=map(list,zip(*keys))
    coverage={}
    for row in db.execute(text("""WITH clubs AS (
        SELECT * FROM unnest(CAST(:leagues AS bigint[]),CAST(:seasons AS bigint[]),CAST(:teams AS bigint[]))
        AS c(league_id,season_id,team_id)
    ), totals AS (
        SELECT league_id,season_id,team_id,max(match_count) max_apps,
          sum(match_count*(stats->>'minutes_played')::float) team_minutes,
          count(*) FILTER (WHERE match_count>0 AND (stats->>'minutes_played' IS NULL OR
            (stat_counts->>'minutes_played')::int IS DISTINCT FROM match_count)) missing_minutes,
          sum(match_count*(stats->>'captain')::float) captains,
          sum(match_count*(stats->>'minutes_played')::float) FILTER (WHERE position_name='Goalkeeper') keeper_minutes
        FROM clubs JOIN player_comp_season_data USING(league_id,season_id,team_id)
        GROUP BY 1,2,3
    ), periods AS (
        SELECT DISTINCT league_id,season_id FROM player_comp_season_data
        WHERE league_id=ANY(CAST(:leagues AS bigint[]))
    ), active AS (
        SELECT p.league_id,max(substring(sample.season_name from '[0-9]{4}')::int) current_year
        FROM periods p CROSS JOIN LATERAL (
          SELECT season_name FROM player_comp_season_data d
          WHERE d.league_id=p.league_id AND d.season_id=p.season_id
          AND d.match_count>0 AND d.season_name IS NOT NULL
          AND d.league_type='league' AND d.league_sub_type='domestic' LIMIT 1
        ) sample GROUP BY p.league_id
    )
    SELECT t.*,a.current_year,count(distinct f.fixture_id) fixtures FROM totals t
    JOIN active a USING(league_id) LEFT JOIN league_match_contributions f
      ON f.league_id=t.league_id AND f.season_id=t.season_id AND t.team_id IN (f.home_team_id,f.away_team_id)
      AND f.included_in_aggregation AND f.kickoff_at<=now()
    GROUP BY 1,2,3,4,5,6,7,8,9"""),dict(leagues=leagues,seasons=seasons,teams=teams)).mappings():
        coverage[row['league_id'],row['season_id'],row['team_id']]=dict(row)
    load_conflicts(db,coverage)
    return history,coverage


def order_candidates(db,report,params,own,pools):
    from .squad_optimization import group_axes
    from .squad_coach import score_candidate
    ids=sorted({c['id'] for p in report['priorities'] for c in p['candidates']})
    if not ids:
        return
    records=db.execute(text("""SELECT player_id,player_name,team_id,league_id,league_name,position_counts,stats,match_count
        FROM player_comp_data WHERE league_sub_type='domestic' AND league_type='league'
        AND (league_id=:league OR player_id=ANY(CAST(:ids AS bigint[])))"""),
        dict(league=params['l'],ids=ids)).mappings()
    stints=defaultdict(list)
    league,team={},{}
    for row in records:
        stints[row['player_id'],row['league_id']].append(row)
    sources=defaultdict(list)
    for (pid,lid), stint in stints.items():
        if pid in ids:
            sources[pid].append((lid,stint))
        if lid!=params['l']:
            continue
        profile=competition_profile(stint)
        if (profile.get('minutes_played') or 0)*profile['match_count']<90:
            continue
        roles=eligible_roles(profile)
        league[pid]=({ROLE_GROUP.get(k,k) for k in roles},profile_metrics(profile))
        local=[r for r in stint if r['team_id']==params['team']]
        if local and pid in own:
            club=competition_profile(local)
            if (club.get('minutes_played') or 0)*club['match_count']>=90:
                team[pid]=dict(name=club.get('player_name'),roles=eligible_roles(club),stats=competition_candidate_metrics(club))
    history,coverage=season_evidence(db,ids)
    fits={}
    for p in report['priorities']:
        group=p['comparisonGroup']
        raw,members,ordered=pools.get(group,({},set(),{}))
        for c in p['candidates']:
            pid=c['id']
            if pid not in fits:
                info={}
                if sources[pid]:
                    lid,stint=max(sources[pid],key=lambda x:(x[0]==params['l'],any(r['team_id']==c['teamId'] for r in x[1]),
                                                            sum(r['match_count'] or 0 for r in x[1]),-x[0]))
                    source=competition_profile(stint)
                    roles=eligible_roles(source)
                    groups={ROLE_GROUP.get(k,k) for k in roles}
                    rivals=[values for player,(positions,values) in league.items() if player!=pid and groups & positions and values]
                    stats=competition_candidate_metrics(source)
                    peers=select_team_peers(roles,[dict(peer,common_metrics=comparable_peer_metrics(stats,peer['stats'])) for peer in team.values()])
                    if roles:
                        info['leagueFit']=fit_score(profile_metrics(source),rivals,roles,MIN_PEERS)
                        info['teamFit']=fit_score(stats,[peer['stats'] for peer in peers],roles,2)
                        info.update(teamPeers=len(peers),leaguePeers=len(rivals))
                fits[pid]=info
            c.update(fits[pid])
            c.update(continuity(c,sources[pid],history[pid],coverage))
            # Independent detail: use supporting raw scouting measures outside
            # the role's lead axis. A constant distribution supplies no rank.
            details=[]
            seen=set(BUNDLES[p['axes'][0]])
            for axis in p['axes'][1:]:
                for name in BUNDLES[axis]:
                    if name in seen: continue
                    seen.add(name)
                    metric=name.lstrip('-')
                    value=raw.get(pid,{}).get(metric)
                    dist=ordered.get(metric,[])
                    if value is None or len(dist)<report['minimumPool']: continue
                    score=rank(value,dist,metric in NEGATIVE)
                    if score is not None:
                        details.append(dict(metric=metric,value=round(value,2),score=score,peers=len(dist)))
            if details:
                c['scoutingCount']=len(details)
                c['scouting']=round(mean(row['score'] for row in details),1)
                c['findings']=sorted(details,key=lambda x:-abs(x['score']-50))[:4]
            c['skill']=c['axes'][p['axes'][0]]
            plan=p.get('coachPlan')
            skills=group_axes(pools.get(group),pid,plan['weights']) if plan else {}
            score_candidate(c,plan,skills)
        p['candidates'] = rank_eligible(p['candidates'])


MIN_FIT = 40


def rank_eligible(players):
    eligible = (c for c in players if all(c.get(k) is None or c[k] >= MIN_FIT
                                          for k in ('teamFit', 'leagueFit')))
    ordered = sorted(eligible, key=lambda c: (c['deviation']['kind'] != 'exact',
                                            -c['score'], -c['fit'], c['id']))[:10]
    for i, candidate in enumerate(ordered, 1):
        candidate['rank'] = i
    return ordered
