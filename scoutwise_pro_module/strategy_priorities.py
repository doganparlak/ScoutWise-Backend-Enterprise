"""Stable English field names match the bilingual strategy editor. Empty lists are context only."""

LINKS = {'Style': {'Balanced': ['passing.connection',
                        'defending.recovery',
                        'defending.duels',
                        'security.retention'],
           'Possession': ['passing.connection', 'security.retention', 'passing.creative'],
           'Direct': ['passing.long', 'defending.aerial', 'shooting.finishing'],
           'Fast transitions': ['defending.recovery', 'passing.creative', 'impact.dribbling'],
           'High pressing': ['defending.recovery', 'defending.duels'],
           'Deep block and counter': ['defending.blocking',
                                      'defending.recovery',
                                      'passing.long',
                                      'impact.dribbling']},
 'Tempo': {'Low': ['passing.connection', 'security.retention'],
           'Medium': ['passing.connection'],
           'High': ['impact.dribbling', 'passing.creative'],
           'Variable': ['passing.connection', 'passing.long']},
 'Passing risk': {'Safe': ['security.retention', 'passing.connection', 'security.errors'],
                  'Balanced risk': ['passing.connection', 'passing.creative'],
                  'Adventurous': ['passing.creative', 'passing.long']},
 'Passing': {'Short': ['passing.connection'],
             'Mixed': ['passing.connection', 'passing.long'],
             'Long': ['passing.long']},
 'Width': {'Narrow': ['passing.connection', 'passing.creative'],
           'Balanced width': ['passing.connection', 'passing.crossing'],
           'Wide': ['passing.crossing', 'impact.dribbling']},
 'Route': {'Central': ['passing.connection', 'passing.creative'],
           'Left wing': ['passing.crossing', 'impact.dribbling'],
           'Right wing': ['passing.crossing', 'impact.dribbling'],
           'Both wings': ['passing.crossing', 'impact.dribbling'],
           'Balanced route': ['passing.creative', 'passing.crossing']},
 'On regain': {'Counter quickly': ['passing.creative', 'impact.dribbling', 'passing.long'],
               'Secure possession': ['security.retention', 'passing.connection'],
               'Read the opposition': []},
 'Build-up plan': {'Build short': ['passing.connection', 'security.retention'],
                   'Bypass pressure with long balls': ['passing.long', 'defending.aerial'],
                   'Mix short and long': ['passing.connection', 'passing.long']},
 'Build-up support': {'Involve goalkeeper': ['passing.connection', 'security.errors'],
                      'Split centre backs': [],
                      'Drop pivot between centre backs': [],
                      'Invert full-back': [],
                      'Use target forward': ['defending.aerial', 'security.retention']},
 'Progression plan': {'Break lines with passes': ['passing.creative'],
                      'Carry forward': ['impact.dribbling', 'security.retention'],
                      'Advance wide': ['impact.dribbling', 'passing.crossing'],
                      'Switch with long passes': ['passing.long']},
 'Progression support': {'Overload centre': ['passing.connection'],
                         'Third-man runs': [],
                         'Overlap full-back': ['passing.crossing'],
                         'Cut inside': [],
                         'Receive between lines': ['passing.connection', 'security.retention']},
 'Final third plan': {'Combine centrally': ['passing.connection', 'passing.creative', 'impact.creation'],
                      'Play in behind': ['passing.creative', 'shooting.finishing'],
                      'Cross from wide': ['passing.crossing', 'defending.aerial'],
                      'Cut back from byline': ['impact.creation', 'passing.creative']},
 'Final third support': {'Near-post runs': [],
                         'Far-post runs': [],
                         'Late box runs': [],
                         'Seek wide one-on-ones': ['impact.dribbling'],
                         'Win second balls outside box': ['defending.recovery']},
 'Block': {'High block': ['defending.recovery', 'defending.duels'],
           'Mid block': ['defending.recovery'],
           'Low block': ['defending.blocking', 'defending.aerial', 'goalkeeping.saves'],
           'Variable block': ['defending.recovery', 'defending.blocking']},
 'Pressure': {'Hold shape': ['security.errors'],
              'Press on triggers': ['defending.recovery'],
              'Press continuously': ['defending.recovery', 'defending.duels']},
 'Marking': {'Zonal': [], 'Man-oriented': ['defending.duels'], 'Hybrid': []},
 'On loss': {'Counterpress': ['defending.recovery', 'defending.duels'],
             'Delay opponent': ['defending.duels'],
             'Recover shape': []},
 'High block plan': {'Force wide': ['defending.duels'],
                     'Show inside': ['defending.recovery'],
                     'Force long balls': ['defending.aerial']},
 'High block support': {'Press back-pass to keeper': [],
                        'Press poor touch': [],
                        'Screen pivot': [],
                        'Press receiving full-back': [],
                        'Push line up': ['defending.offsides']},
 'Mid block plan': {'Protect centre': ['defending.recovery'],
                    'Trap wide': ['defending.duels', 'defending.recovery'],
                    'Steer to one wing': []},
 'Mid block support': {'Compact lines': [],
                       'Shift ball-side': [],
                       'Deny switches': [],
                       'Press back-to-goal receiver': ['defending.duels'],
                       'Win second balls': ['defending.recovery']},
 'Low block plan': {'Defend central box': ['defending.blocking', 'defending.aerial', 'goalkeeping.saves'],
                    'Stop crosses at source': ['defending.duels', 'defending.recovery'],
                    'Protect depth': ['security.errors']},
 'Low block support': {'Cover near post': [],
                       'Cover far post': [],
                       'Intercept cutbacks': ['defending.recovery'],
                       'Block shooting lanes': ['defending.blocking'],
                       'Track clearances': ['defending.recovery']}}


def strategy_priorities(strategy):
    """Split each preference equally across its observable indicators."""
    totals = {}
    used = set()
    for line in strategy.splitlines():
        field, _, value = line.partition(': ')
        for option in value.split(' / '):
            keys = LINKS.get(field, {}).get(option, [])
            if not keys or (field, option) in used:
                continue
            used.add((field, option))
            for key in keys:
                totals[key] = totals.get(key, 0) + 1 / len(keys)
    return totals

FORMATIONS = set("""
2-3-5 2-4-4 2-3-2-3 3-2-5 3-2-4-1 3-3-4 3-4-3 3-4-2-1 3-4-1-2 3-5-2 3-1-4-2
4-3-3 4-2-3-1 4-4-2 4-4-1-1 4-1-4-1 4-1-2-1-2 4-2-2-2 4-3-1-2 4-5-1 4-6-0
5-4-1 5-3-2 5-2-3 5-2-2-1 6-3-1 6-4-0
""".split())
SHAPE_FIELDS = {s + ' formation' for s in (
    'General', 'In possession', 'Build-up', 'Progression', 'Final third',
    'Out of possession', 'High block', 'Mid block', 'Low block'
)}


def valid_plan(value):
    """Persist only round-trippable field/option pairs in the existing strategy text columns."""
    seen = set()
    for line in value.splitlines():
        key, _, raw = line.partition(': ')
        choices = raw.split(' / ')
        allowed = FORMATIONS if key in SHAPE_FIELDS else LINKS.get(key, {})
        if key in seen or len(choices) > (2 if key.endswith(' support') else 1):
            return False
        if len(set(choices)) != len(choices) or not all(c in allowed for c in choices):
            return False
        seen.add(key)
    return 'Style' in seen


# Heuristics for the demands of a shape, not evidence of minutes in that shape.
PHASES = {
    'In possession': ('Build-up', 'Progression', 'Final third'),
    'Out of possession': ('High block', 'Mid block', 'Low block'),
}


# Only expand a user's filter. Never pool minutes before deciding secondary eligibility.
FAMILIES = {
    'GK': ('GK',), 'CB': ('CB', 'LCB', 'RCB'),
    'LB': ('LB', 'LWB'), 'RB': ('RB', 'RWB'),
    'CDM': ('CDM', 'LDM', 'RDM'), 'CM': ('CM', 'LCM', 'RCM'),
    'CAM': ('CAM', 'LAM', 'RAM'), 'CF': ('CF', 'LCF', 'RCF'),
    'LW': ('LW', 'LM'), 'RW': ('RW', 'RM'),
}
FAMILY = {code: group for group, members in FAMILIES.items() for code in members}


def candidate_positions(selected):
    return {code for choice in selected for code in FAMILIES[FAMILY[choice]]}


def formation_priorities(strategy, role):
    shapes = {k: v for k, _, v in (line.partition(': ') for line in strategy.splitlines())
              if k in SHAPE_FIELDS and v in FORMATIONS}
    result = {}
    for side, phases in PHASES.items():
        base = shapes.get(side + ' formation', shapes.get('General formation'))
        for phase in phases:
            shape = shapes.get(phase + ' formation', base)
            if not shape:
                continue
            # Each configured phase contributes one equal vote. Explicit shapes replace inherited ones.
            keys = _shape_demands(shape, FAMILY[role], phase, side == 'In possession')
            for key, weight in zip(keys, (40, 35, 25), strict=True):
                result[key] = result.get(key, 0) + weight
    return result


def _shape_demands(shape, role, phase, attacking):
    lines = [int(n) for n in shape.split('-')]
    back, front = lines[0], lines[-1]
    lone_wide = shape in ('3-5-2','3-4-1-2','3-4-2-1','5-3-2','4-1-2-1-2')
    build = phase == 'Build-up'
    final = phase == 'Final third'
    deep = phase == 'Low block'
    high = phase == 'High block'
    if role == 'GK':
        if attacking:
            return ('passing.connection' if build or back <= 3 else 'passing.long',
                    'security.errors', 'security.retention')
        return ('goalkeeping.claims' if deep or back >= 5 else 'goalkeeping.saves',
                'security.errors', 'goalkeeping.saves' if deep or back >= 5 else 'goalkeeping.claims')
    if role == 'CB':
        if attacking:
            return ('passing.connection', 'passing.long' if back >= 4 else 'security.retention',
                    'security.errors' if build else 'passing.creative')
        return ('defending.blocking' if deep else 'defending.duels',
                'defending.recovery' if back <= 3 else 'defending.aerial', 'security.errors')
    if role in ('LB','RB'):
        if attacking:
            if lone_wide or back == 3:
                return ('passing.crossing','impact.dribbling','passing.connection')
            return ('passing.connection','security.retention' if build else 'passing.crossing','defending.recovery')
        return ('defending.duels','defending.blocking' if deep or back >= 5 else 'defending.recovery','security.errors')
    if role in ('LW','RW'):
        if attacking:
            if build:
                return ('security.retention','passing.connection','impact.dribbling')
            if lone_wide or front >= 4:
                return ('impact.dribbling','passing.crossing','security.retention')
            if final and front == 3:
                return ('shooting.finishing','impact.dribbling','shooting.threat')
            return ('impact.dribbling','impact.creation','passing.crossing')
        return ('defending.recovery','defending.duels',
                'defending.blocking' if deep else 'impact.involvement' if high else 'security.retention')
    if role == 'CDM':
        if attacking:
            return ('passing.connection','security.errors' if build else 'security.retention','passing.long')
        return ('defending.recovery','defending.duels','defending.aerial' if deep else 'security.errors')
    if role == 'CM':
        if attacking:
            return ('passing.connection','security.retention' if lines[1] <= 2 else 'passing.creative',
                    'impact.creation' if final else 'passing.long')
        return ('defending.recovery','defending.duels','security.retention')
    if role == 'CAM':
        return (('passing.creative','impact.creation','shooting.threat' if final else 'security.retention')
                if attacking else ('defending.recovery','defending.duels','impact.involvement'))
    if role == 'CF':
        if attacking:
            if front == 0:
                return ('passing.creative','impact.creation','passing.connection')
            return ('shooting.finishing' if final else 'security.retention',
                    'shooting.quality','defending.aerial' if front == 1 else 'shooting.threat')
        return ('defending.recovery','defending.aerial' if front == 1 else 'defending.duels','impact.involvement')
    raise ValueError('Unknown position')
