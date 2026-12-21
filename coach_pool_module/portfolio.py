"""Authenticated, user-owned coach portfolios."""
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from coach_pool_module.portraits import coach_payload
from sqlalchemy import text

from api_module.database import get_db
from api_module.utilities import require_auth
from coach_pool_module.coach_pool import CoachPoolRow, CoachPoolSearchIn, search_coaches

router = APIRouter()


class FavoriteCoachIn(BaseModel):
    coach: CoachPoolRow


def favorite_out(row, db):
    return {'favoriteId': str(row['id']), 'coach': coach_payload(db, row['coach_payload'], row.get('coach_id')),
            'createdAt': row['created_at'], 'updatedAt': row['updated_at'],
            'latestReportId': str(row['latest_report_id']) if row.get('latest_report_id') else None}


@router.get('/favorite-coaches')
def list_coaches(user_id: str = Depends(require_auth), db=Depends(get_db)):
    rows = db.execute(text('''SELECT f.id, f.coach_id, f.coach_payload, f.created_at, f.updated_at,
        (SELECT r.id FROM enterprise_coach_reports r WHERE r.user_id=f.user_id AND r.coach_id=f.coach_id
         ORDER BY r.created_at DESC, r.id LIMIT 1) AS latest_report_id
        FROM enterprise_favorite_coaches f WHERE f.user_id=:user_id
        ORDER BY f.created_at DESC, f.id'''), {'user_id': user_id}).mappings().all()
    return [favorite_out(row, db) for row in rows]


@router.post('/favorite-coaches')
def create_coach(payload: FavoriteCoachIn, user_id: str = Depends(require_auth), db=Depends(get_db)):
    if payload.coach.coachId <= 0:
        raise HTTPException(422, 'Invalid coach ID')
    candidates = search_coaches(db, CoachPoolSearchIn(coachId=payload.coach.coachId))
    coach = next((row for row in candidates if row['id'] == payload.coach.id), None)
    if not coach:
        raise HTTPException(404, 'Coach profile not found')
    row = db.execute(text('''INSERT INTO enterprise_favorite_coaches (user_id, coach_id, coach_payload)
        VALUES (:user_id, :coach_id, CAST(:payload AS jsonb))
        ON CONFLICT (user_id, coach_id) DO UPDATE SET
            coach_payload=EXCLUDED.coach_payload, updated_at=now()
        RETURNING id, coach_id, coach_payload, created_at, updated_at'''),
        {'user_id': user_id, 'coach_id': coach['coachId'], 'payload': json.dumps(coach)}).mappings().one()
    result = favorite_out(row, db)
    db.commit()
    return result


@router.delete('/favorite-coaches/{favorite_id}', status_code=204)
def delete_coach(favorite_id: UUID, user_id: str = Depends(require_auth), db=Depends(get_db)):
    deleted = db.execute(text('''DELETE FROM enterprise_favorite_coaches
        WHERE id=:id AND user_id=:user_id'''), {'id': str(favorite_id), 'user_id': user_id}).rowcount
    if not deleted:
        raise HTTPException(404, 'Saved coach not found')
    db.commit()
