"""Compare unrounded role shares using the portal's exported discovery budgets."""
import json
from math import floor
from pathlib import Path

from .strategy_priorities import FAMILY

PRESETS = json.loads(Path(__file__).with_suffix('.json').read_text())


def distribution(position, stats):
    if not isinstance(stats, dict):
        return {}
    scores = {}
    for preset in PRESETS:
        if position not in preset['positions']:
            continue
        total = used = coverage = 0
        for weight, groups in preset['budget']:
            available = [(stats[k], w) for k, w in groups.items()
                         if type(stats.get(k)) in (int, float) and 0 <= stats[k] <= 1]
            budget = sum(w for _, w in available)
            if budget:
                coverage += weight * budget
                used += weight
                total += weight * sum(v * w for v, w in available) / budget
        if coverage < 6000 or not used:
            return {}
        scores[preset['id']] = (floor(total * 1000 / used + .5) / 10) ** 1.5
    mass = sum(scores.values())
    return {key: value / mass for key, value in scores.items()} if mass and len(scores) > 1 else {}


def profiles(roles, stats):
    return {code: shares for code in roles
            if (shares := distribution(FAMILY.get(code, code), (stats or {}).get(code)))}


def overlap(source, candidate, shares):
    # Prefer exact positions, allowing same-side wing pairs as in discovery.
    score = mass = 0
    for code, reference in source.items():
        other = candidate.get(code) or next((v for k, v in candidate.items()
            if FAMILY.get(code) in ('LW', 'RW') and FAMILY.get(k) == FAMILY[code]), None)
        if other and reference.keys() == other.keys():
            score += shares[code] * sum(min(v, other[k]) for k, v in reference.items())
            mass += shares[code]
    return score / mass if mass else None
