"""Read-only, single-spell tactical evidence for squad optimization."""
from collections import defaultdict
from statistics import mean, pstdev

from coach_pool_module import profiles
from coach_pool_module.classification import rank_styles


def spell_catalog(games, team):
    meta = {}
    player_rows, _ = profiles.player_samples([g['details'] for g in games if g.get('details')],team,meta)
    columns = defaultdict(list)
    for game in games:
        pair = game['team_contributions']
        # Adapt the archived paired totals to the same extractor as coach reports.
        stats = []
        for tid, row in pair.items():
            metrics = dict(row.get('opponent_inputs') or {}) if int(tid)!=team else {}
            metrics.update(row['metrics'])
            stats.extend(dict(participant_id=int(tid),type=dict(name=k),data=dict(value=v))
                         for k,v in metrics.items() if v is not None)
        sample = profiles.extract_match(dict(participants=[dict(id=int(i)) for i in pair],
                                             statistics=stats), team, meta)
        sample.update(player_rows.get(game['fixture_id'],{}))
        profiles.add_context_rates(sample,meta)
        for key, value in sample.items():
            if value[1]>0:
                columns[key].append(value)
    catalog={}
    for key, values in columns.items():
        if len(values)<5 or len(values)<.7*len(games):
            continue
        factor=100 if meta[key]['percentage'] and key!='Ball Possession %' else 1
        observations=[a*factor/b for a,b in values]
        catalog[key]=dict(seasons=[dict(value=round(factor*sum(a for a,b in values)/sum(b for a,b in values),3),
              covered=len(values),matches=len(games),matchValues=observations,
              matchVariation=pstdev(observations)/max(abs(mean(observations)),.001))])
    return catalog


# Tactical translations are explicit, not inferred player actions. Each role
# must have two measurable skills. No new needs are created here.
PROFILES = {
    'combination': {'CM':'passing.connection passing.creative','CAM':'passing.creative impact.creation',
                    'W':'passing.connection impact.creation','CF':'security.retention passing.creative'},
    'possession': {'CM':'passing.connection security.retention','CDM':'passing.connection security.retention',
                   'CB':'passing.connection passing.long','FB':'passing.connection security.retention',
                   'W':'passing.connection security.retention','CF':'security.retention passing.creative'},
    'positional': {'CM':'passing.connection passing.creative','CAM':'passing.creative impact.creation',
                   'CB':'passing.connection passing.long','FB':'passing.connection passing.crossing'},
    'direct': {'CM':'passing.long passing.connection','CB':'passing.long defending.aerial',
               'GK':'passing.long goalkeeping.claims','CF':'defending.aerial security.retention',
               'W':'impact.dribbling passing.crossing'},
    'wide': {'FB':'passing.crossing passing.connection','W':'passing.crossing impact.dribbling',
             'CF':'defending.aerial shooting.threat'},
    'vertical': {'CM':'passing.creative passing.long','CAM':'passing.creative impact.creation',
                 'CF':'shooting.threat shooting.quality'},
    'transition': {'W':'impact.dribbling impact.creation','CF':'shooting.threat shooting.finishing',
                   'CAM':'passing.creative impact.dribbling','CM':'defending.recovery passing.creative'},
    'free': {'W':'impact.dribbling impact.creation','CAM':'impact.dribbling passing.creative'},
    'deep': {'CB':'defending.blocking defending.aerial','FB':'defending.aerial defending.duels',
             'CDM':'defending.recovery defending.duels','GK':'goalkeeping.saves goalkeeping.claims'},
    'man': {'CB':'defending.duels defending.aerial','FB':'defending.duels defending.recovery',
            'CDM':'defending.duels defending.recovery'},
    'reactive': {'CB':'defending.blocking defending.recovery','GK':'goalkeeping.saves goalkeeping.claims'},
}
for identity in ('aggressive','high','counterpress','midblock','zone'):
    PROFILES[identity]={role:'defending.recovery defending.duels' for role in ('CB','FB','CDM','CM')}
    if identity in ('high','counterpress','aggressive'):
        PROFILES[identity].update(W='defending.recovery impact.dribbling',CF='defending.recovery shooting.threat')
EXTRA_AXES = {axis for roles in PROFILES.values() for pair in roles.values() for axis in pair.split()}


def styles(games,team):
    from coach_pool_module.archetypes import ATTACK, DEFENCE
    if len(games)<8:
        return {}
    catalog=spell_catalog(games,team)
    result={}
    for side,labels in [('attack',ATTACK),('defence',DEFENCE)]:
        for row in rank_styles(catalog,side):
            name=row['id']
            if name not in PROFILES or row['coverage']<.65 or row['statisticalFit']<.50:
                continue
            signals=[s for s in row['signals'] if s['support']>=.5 and s['coverage']>=.7]
            if len(signals)<2:
                continue
            signals.sort(key=lambda s:-s['support']*s['weight'])
            facts=[dict(metric=s['metric'],value=round(s['value'],2),
                       covered=catalog[s['metric']]['seasons'][0]['covered']) for s in signals[:2]]
            result[name]=dict(side=side,coverage=row['coverage'],id=name,tr=labels[name][0],en=labels[name][1],
                              fit=round(row['statisticalFit']*100,2),facts=facts)
    return result


def role_plan(p,coach,shapes,groups):
    if not coach or not coach.get('styles'):
        return None
    role='FB' if p['role'] in ('LB','RB') else p['role']
    group=groups.index(p['comparisonGroup'])
    known=[(shapes[f['formation']][group],f['matches']) for f in coach['formations'] if f['formation'] in shapes]
    total=sum(n for _,n in known)
    present=sum(n for slots,n in known if slots>0)
    if total<max(5,.6*coach['matches']) or present<max(5,.5*total):
        return None
    weights=defaultdict(float)
    eligible=[]
    for style in coach['styles'].values():
        pair=PROFILES[style['id']].get(role)
        if not pair:
            continue
        # The shape gates relevance, never adds another slot or depth bonus.
        # A lone striker carries the linking task in combination attacks.
        first,second=pair.split()
        if role=='CF' and style['id']=='combination' and sum(n for slots,n in known if slots==1)>total/2:
            first,second='security.retention','passing.connection'
        # Restrict to mapped roles, then favour evidence that also measures
        # the specific need. Match coverage discounts partial observations.
        overlap=len({first,second}.intersection(p.get('axes',())))
        relevance=style['fit']*style['coverage']*(1+.1*overlap)
        eligible.append((relevance,style,first,second))
    if not eligible:
        return None
    chosen=sorted(eligible,key=lambda row:(-row[0],-row[1]['fit'],row[1]['id']))[:2]
    profiles=[]
    for _,style,first,second in chosen:
        weights[first]+=style['fit']*.6
        weights[second]+=style['fit']*.4
        profiles.append(dict(**style,skills=[first,second]))
    total_weight=sum(weights.values())
    normalized={k:v/total_weight for k,v in weights.items()}
    strength=mean(style['fit'] for style in profiles)/100
    # Only reinforce an established need. Shape frequency gates the effect,
    # never counting player workload or slot totals again.
    return dict(profiles=profiles,weights=normalized,used=present,known=total,
                multiplier=round(1+.10*strength*present/total,5))


def score_candidate(c, plan, skills):
    base={'fit':40,'skill':15,'leagueFit':15,'teamFit':15,'scouting':10,'continuity':5}
    used={k:w for k,w in base.items() if c.get(k) is not None}
    total=sum(used.values())
    raw=sum(c[k]*w for k,w in used.items())/total
    share=1
    if plan and all(skills.get(k) is not None for k in plan['weights']):
        c['coachSkills']=skills
        c['coachFit']=round(sum(skills[k]*w for k,w in plan['weights'].items()),2)
        c['baseScore']=round(raw,2)
        share=.85
    c['weights']={k:w*100/total*share for k,w in used.items()}
    c['contributions']={k:c[k]*w/total*share for k,w in used.items()}
    if share<1:
        c['weights']['coachFit']=15
        c['contributions']['coachFit']=.15*c['coachFit']
        raw=raw*share+c['contributions']['coachFit']
    c['score']=round(raw,2)
