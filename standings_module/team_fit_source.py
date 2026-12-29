"""Read a complete published competition snapshot for Team Fit without refreshing it."""
from sqlalchemy import text

from match_report_module.report import (
    TEAM_METRIC_CATEGORY, _add_match_attack_balances, _categorize, _derive_team_percentages,
)
from standings_module.metrics import TEAM_ADVANCED_METRICS, VERSION

# Match reports use provider labels for expected values, league rows use canonical names.
_SOURCE = {label: source for source, (_, label) in TEAM_METRIC_CATEGORY.items()}
_EXPECTED = {"Expected Goals", "Expected Goals On Target", "Shooting Performance"} | (
    TEAM_ADVANCED_METRICS - {"Expected Goals Against (xGA)"}
)


def _team(team_id, row):
    values = row["metrics"]
    categories, extras = _categorize([
        {"name": _SOURCE.get(name, name), "data": {"value": value}}
        for name, value in values.items()
        if name not in _EXPECTED and name != "Expected Goals Against (xGA)"
    ], TEAM_METRIC_CATEGORY)
    _derive_team_percentages(categories)
    extras.extend({"name": _SOURCE.get(name, name), "value": values[name]}
                  for name in sorted(_EXPECTED.intersection(values)))
    return {"id": int(team_id), "name": row["name"], "categories": categories, "extra_metrics": extras}


def league_reports(db, league_id, team_id):
    """None means unregistered league. An empty list means insufficient local data."""
    # Refresh timing belongs to the worker. Keep the league row even when no
    # eligible matches exist so only unregistered leagues use the provider.
    # Fetch only
    # lineup fields used for membership; peer stats still come from player_comp_data.
    rows = db.execute(text("""
        WITH latest AS (
            SELECT season_id, fixture_count, computed_at
            FROM league_season_summaries WHERE league_id=:league
            ORDER BY season_name DESC NULLS LAST, season_id DESC LIMIT 1
        )
        SELECT m.fixture_id, m.team_contributions, m.calculation_version,
               (SELECT jsonb_agg(jsonb_build_object('player_id', p->'playerId', 'minutes', p->'minutes',
                    'player_name', p->'name', 'player_image_url', p->'imageUrl'))
                FROM jsonb_array_elements(m.player_contributions) p
                WHERE p->>'teamId'=CAST(:team AS text)) AS lineup
        FROM latest s LEFT JOIN league_match_contributions m ON m.season_id=s.season_id
          AND m.league_id=:league AND m.included_in_aggregation
          AND :team IN (m.home_team_id,m.away_team_id)
          AND s.computed_at IS NOT NULL
          AND s.fixture_count=(SELECT count(*) FROM league_match_contributions c
              WHERE c.league_id=:league AND c.season_id=s.season_id AND c.included_in_aggregation)
        ORDER BY m.kickoff_at DESC, m.fixture_id DESC
    """), {"league": league_id, "team": team_id}).mappings()
    reports = []
    for row in rows:
        sides = row["team_contributions"]
        if (row["calculation_version"] != VERSION or not sides or len(sides) != 2
                or str(team_id) not in sides or any(not s.get("metrics") or not s.get("name") for s in sides.values())
                or not row["lineup"]):
            return []
        teams = [_team(key, side) for key, side in sides.items()]
        _add_match_attack_balances(teams)
        lineups = [{**p, "team_id": team_id, "extra_metrics": [{"name": "Minutes Played", "value": p["minutes"]}]}
                   for p in row["lineup"] if p["player_id"] and (p["minutes"] or 0) > 0]
        if not lineups:
            return []
        reports.append({"teams": teams, "lineups": lineups})
    return reports or None
