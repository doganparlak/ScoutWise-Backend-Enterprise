"""Read one player_data record by ID without name search or conversation state."""
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_module.utilities import normalize_lang
from constants_module.constants import ROLE_SHORT_TO_LONG
from report_module.utilities import norm_name

ALLOWED_METRICS = {
    "Duels Won", "Clearances", "Chances Created", "Accurate Crosses", "Clearance Offline",
    "Ball Recovery", "Saves Insidebox", "Man Of Match", "Penalties Committed",
    "Dispossessed", "Fouls", "Goals Conceded", "Shots On Target", "Shots On Target (%)", "Expected Goals", "Expected Goals On Target", "Shooting Performance", "Shot Quality (%)", "On-Target Shot Quality (%)", "Goal Conversion (%)", "On-Target to Goal Conversion (%)",
    "Accurate Passes", "Penalties Scored", "Tackles Won", "Aerials Won (%)",
    "Through Balls", "Offsides Provoked", "Penalties Missed", "Good High Claim",
    "Big Chances Created", "Penalties Won", "Dribbled Past", "Punches", "Yellow Cards",
    "Assists", "Assist Efficiency (%)", "Blocked Shots", "Backward Passes", "Hit Woodwork", "Shots Total",
    "Shots Blocked", "Dribble Attempts", "Penalties Saved", "Long Balls Won (%)",
    "Long Balls Won", "Long Balls", "Tackles", "Aerials", "Offsides", "Possession Lost",
    "Successful Dribbles", "Goalkeeper Goals Conceded", "Total Crosses", "Total Duels",
    "Error Lead To Goal", "Saves", "Successful Crosses (%)", "Big Chances Missed",
    "Own Goals", "Key Passes", "Yellow & Red Cards", "Minutes Played",
    "Accurate Passes (%)", "Aerials Won", "Goals", "Touches", "Passes", "Duels Lost",
    "Last Man Tackle", "Shots Off Target", "Interceptions", "Turn Over",
    "Tackles Won (%)", "Aerials Lost", "Duels Won (%)", "Red Cards", "Captain",
    "Passes In Final Third", "Rating", "Fouls Drawn", "Error Lead To Shot",
    "Through Balls Won", "Dribble Accuracy (%)",
}

ROLE_CODE_BY_KEY = {norm_name(code): long_name for code, long_name in ROLE_SHORT_TO_LONG.items()}
ROLE_LONG_BY_KEY = {norm_name(long_name): long_name for long_name in ROLE_SHORT_TO_LONG.values()}


def canonical_position(value: Optional[Any]) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    key = norm_name(text)
    return ROLE_CODE_BY_KEY.get(key) or ROLE_LONG_BY_KEY.get(key) or text


def _num(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().replace("%", "")
    if not text:
        return None
    try:
        return float(text)
    except Exception:
        return None


DERIVED_STAT_FORMULAS = {
    "Shot Quality (%)": ("Expected Goals", "Shots Total"),
    "On-Target Shot Quality (%)": ("Expected Goals On Target", "Shots On Target"),
    "Goal Conversion (%)": ("Goals", "Shots Total"),
    "On-Target to Goal Conversion (%)": ("Goals", "Shots On Target"),
    "Assist Efficiency (%)": ("Assists", "Key Passes"),
    "Dribble Accuracy (%)": ("Successful Dribbles", "Dribble Attempts"),
}


def _derived_stat_value(metric: str, metadata: Dict[str, Any]) -> Optional[float]:
    formula = DERIVED_STAT_FORMULAS.get(metric)
    if not formula:
        return None
    numerator_key, denominator_key = formula
    numerator = _num((metadata or {}).get(numerator_key))
    denominator = _num((metadata or {}).get(denominator_key))
    if numerator is None or denominator is None or abs(denominator) <= 1e-9:
        return None
    return round((numerator / denominator) * 100.0, 2)


def _position(metadata: dict) -> Optional[str]:
    counts = metadata.get("position_counts")
    primary, highest = None, 0.0
    if isinstance(counts, dict):
        for raw_role, value in counts.items():
            role = canonical_position(raw_role)
            try:
                count = float(value)
            except (TypeError, ValueError):
                continue
            if role and count > highest:
                primary, highest = role, count
    return (
        primary
        or canonical_position(metadata.get("primary_position_code"))
        or canonical_position(metadata.get("position_name"))
        or canonical_position(metadata.get("position"))
    )


def _stats(metadata: dict) -> list[dict]:
    stats = []
    for metric in ALLOWED_METRICS:
        value = _num(metadata.get(metric))
        if value is None:
            value = _derived_stat_value(metric, metadata)
        # Keep rare nonzero events, including negative performance deltas.
        if value is not None and value != 0:
            stats.append({"metric": metric, "value": value})
    return stats


def build_inspection_player(record_id: int, metadata: dict) -> dict:
    position = _position(metadata)
    age = _num(metadata.get("age"))
    name = metadata.get("player_name") or metadata.get("name")
    league = metadata.get("league_name") or metadata.get("league")
    profile = {
        "id": record_id,
        "name": name,
        "gender": metadata.get("gender"),
        "height": _num(metadata.get("height")),
        "weight": _num(metadata.get("weight")),
        "age": int(round(age)) if age is not None else None,
        "nationality": metadata.get("nationality_name") or metadata.get("nationality") or metadata.get("country"),
        "team": metadata.get("team_name") or metadata.get("team") or metadata.get("club"),
        "league": league,
        "league_name": league,
        "match_count": _num(metadata.get("match_count")),
        "roles": [position] if position else [],
        "playerId": metadata.get("player_id"),
    }
    for key in (
        "position_counts", "position_count_total", "position_names_seen", "primary_position_code",
        "potential", "form", "is_on_loan", "contract_team_id", "contract_team_name",
        "loan_end_date", "contract_end_date", "end_date",
    ):
        profile[key] = metadata.get(key)
    return {"id": record_id, "name": name or "", "meta": profile, "stats": _stats(metadata)}


def inspect_player(db: Session, player_id: int, language: Optional[str]) -> dict:
    row = db.execute(
        text("SELECT id, metadata FROM player_data WHERE id = :id LIMIT 1"),
        {"id": player_id},
    ).mappings().first()
    if not row:
        raise HTTPException(
            status_code=404,
            detail="Seçilen oyuncu artık mevcut değil. Lütfen yeniden ara." if normalize_lang(language) == "tr"
            else "The selected player is no longer available. Please search again.",
        )
    player = build_inspection_player(row["id"], row["metadata"] or {})
    # Retain the response envelope used by older inspection clients.
    return {"response": "", "data": {"players": [player]}, "response_parts": []}
