"""Strategy-only fit. Never consume search filters, preferences or model output."""
from math import isfinite
from fastapi import HTTPException
from sqlalchemy import text

from .league_fit_verdict import verdict_for_score
from .strategy_priorities import FAMILY, formation_priorities, strategy_priorities, valid_plan
from .team_fit import eligible_roles


def assess_plan(strategy, roles, percentiles):
    if not valid_plan(strategy):
        raise HTTPException(422, 'Set a structured strategy first')
    tactics = strategy_priorities(strategy)
    candidates = []
    for role in sorted(set(roles) & set(percentiles) & set(FAMILY)):
        stats = percentiles[role]
        relevant = {key: weight for key, weight in tactics.items()
                    if key.startswith(('passing.', 'security.'))
                    or key.startswith('goalkeeping.') == (role == 'GK')}
        shape = formation_priorities(strategy, role)
        weights = {}
        # Within the strategy alone, preserve the 30:10 tactical/shape ratio.
        for source, share in ((relevant, 3), (shape, 1)):
            total = sum(source.values())
            for key, weight in source.items():
                weights[key] = weights.get(key, 0) + share * weight / total
        available = {key: weight for key, weight in weights.items()
                     if isinstance(stats.get(key), (float, int)) and isfinite(stats[key])
                     and 0 <= stats[key] <= 1}
        used = sum(available.values())
        if not used or used < .6 * sum(weights.values()) - 1e-9:
            continue
        score = 100 * sum(stats[key] * weight for key, weight in available.items()) / used
        candidates.append((score, used / sum(weights.values()), roles[role], role, available))
    if not candidates:
        raise HTTPException(422, 'Insufficient evidence for this strategy')
    score, coverage, _, role, weights = max(candidates)
    return dict(key=verdict_for_score(score), score=round(score, 1), role=role, coverage=round(coverage, 4),
                evidence={key: dict(weight=round(w / sum(weights.values()), 5),
                                    percentile=percentiles[role][key]) for key,w in weights.items()})


def strategy_verdict(db, strategy, metadata):
    player_id = metadata.get('player_id')
    if not player_id:
        raise HTTPException(422, 'Missing player identity')
    stats = db.execute(text("""SELECT roles FROM player_discovery_scores
        WHERE player_id = :pid AND status='eligible'"""), {'pid': int(float(player_id))}).scalar()
    from .discovery import discovery_config
    roles = eligible_roles(metadata)
    verdict = assess_plan(strategy, roles, stats or {})
    # Reuse the same eligible position snapshots for the separate role comparison.
    profiles = [dict(position=code if code in ("LM", "RM") else FAMILY[code], stats=stats[code])
                for code in roles if code in FAMILY and code in stats]
    return verdict, dict(roles=profiles, **discovery_config())
