from __future__ import annotations

from typing import Any, Dict

from fastapi import HTTPException
from scoutwise_pro_module.strategy_priorities import valid_plan
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_module.models import (
    EnterpriseProStrategyIn,
    EnterpriseProStrategyOut,
    EnterpriseProStrategySavedIn,
    EnterpriseProStrategySavedOut,
)


def get_strategy(db: Session, user_id: str) -> EnterpriseProStrategyOut:
    row = db.execute(
        text(
            """
            SELECT strategy, updated_at
            FROM enterprise_pro_active_strategies
            WHERE user_id = :user_id
            LIMIT 1
            """
        ),
        {"user_id": user_id},
    ).mappings().first()
    if not row:
        return EnterpriseProStrategyOut(strategy="", updatedAt=None)
    return EnterpriseProStrategyOut(
        strategy=row["strategy"] or "",
        updatedAt=row["updated_at"].isoformat() if row["updated_at"] else None,
    )


def save_strategy(db: Session, user_id: str, payload: EnterpriseProStrategyIn) -> EnterpriseProStrategyOut:
    if payload.strategy.strip() and not valid_plan(payload.strategy.strip()):
        raise HTTPException(422, "Select a valid game plan")
    row = db.execute(
        text(
            """
            INSERT INTO enterprise_pro_active_strategies (user_id, strategy, created_at, updated_at)
            VALUES (:user_id, :strategy, NOW(), NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET strategy = EXCLUDED.strategy,
                updated_at = NOW()
            RETURNING strategy, updated_at
            """
        ),
        {"user_id": user_id, "strategy": payload.strategy.strip()},
    ).mappings().first()
    db.commit()
    return EnterpriseProStrategyOut(
        strategy=row["strategy"] or "",
        updatedAt=row["updated_at"].isoformat() if row["updated_at"] else None,
    )


def _strategy_saved_out(row: Dict[str, Any]) -> EnterpriseProStrategySavedOut:
    return EnterpriseProStrategySavedOut(
        id=str(row["id"]),
        strategyName=row["strategy_name"] or "Default Strategy",
        strategy=row["strategy"] or "",
        createdAt=row["created_at"].isoformat() if row["created_at"] else "",
        updatedAt=row["updated_at"].isoformat() if row["updated_at"] else "",
    )


def list_strategies(db: Session, user_id: str) -> list[EnterpriseProStrategySavedOut]:
    rows = db.execute(
        text(
            """
            SELECT id, strategy_name, strategy, created_at, updated_at
            FROM enterprise_pro_strategies
            WHERE user_id = :user_id
            ORDER BY updated_at DESC
            """
        ),
        {"user_id": user_id},
    ).mappings().all()
    return [_strategy_saved_out(row) for row in rows]


def save_named_strategy(db: Session, user_id: str, payload: EnterpriseProStrategySavedIn) -> EnterpriseProStrategySavedOut:
    if not valid_plan(payload.strategy.strip()):
        raise HTTPException(422, "Select a valid game plan")
    row = db.execute(
        text(
            """
            INSERT INTO enterprise_pro_strategies (user_id, strategy_name, strategy, created_at, updated_at)
            VALUES (:user_id, :strategy_name, :strategy, NOW(), NOW())
            ON CONFLICT (user_id, lower(strategy_name)) DO UPDATE
            SET strategy = EXCLUDED.strategy,
                updated_at = NOW()
            RETURNING id, strategy_name, strategy, created_at, updated_at
            """
        ),
        {
            "user_id": user_id,
            "strategy_name": payload.strategyName.strip() or "Default Strategy",
            "strategy": payload.strategy.strip(),
        },
    ).mappings().first()
    db.commit()
    return _strategy_saved_out(row)


def delete_named_strategy(db: Session, user_id: str, strategy_id: str) -> None:
    result = db.execute(
        text(
            """
            DELETE FROM enterprise_pro_strategies
            WHERE user_id = :user_id AND id = :strategy_id
            """
        ),
        {"user_id": user_id, "strategy_id": strategy_id},
    )
    db.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Strategy not found")


def get_player_percentiles(db: Session, player_id: int) -> Dict[str, Any]:
    """Read-only inspect data, bound to the selected player_data row ID."""
    from report_module.percentiles import build_domestic_percentiles
    from report_module.metric_validation import sanitize_percentages
    if player_id <= 0:
        raise HTTPException(status_code=422, detail="Invalid player ID")
    row = db.execute(text("SELECT metadata FROM player_data WHERE id = :id LIMIT 1"),
                     {"id": player_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Player not found")
    return sanitize_percentages(build_domestic_percentiles(db, dict(row['metadata'] or {})))
