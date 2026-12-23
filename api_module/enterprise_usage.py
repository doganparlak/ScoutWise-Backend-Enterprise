"""Enterprise web account access and usage ledger."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

ENTERPRISE_ADMIN_EMAILS = {"dgnprlk@gmail.com", "cemzengin@gmail.com"}


def is_enterprise_admin(db: Session, user_id: str) -> bool:
    email = db.execute(text("""
        SELECT lower(trim(email)) FROM public.enterprise_users WHERE id = :id AND is_email_verified
    """), {"id": user_id}).scalar_one_or_none()
    return email in ENTERPRISE_ADMIN_EMAILS


def usage_ledger_available(db: Session) -> bool:
    return bool(db.execute(
        text("""
            SELECT to_regclass('public.enterprise_usage_grants') IS NOT NULL
               AND to_regclass('public.enterprise_usage_events') IS NOT NULL
        """)
    ).scalar_one())


# Legacy invites have no access_type until the migration runs.
AGREEMENT_PERMISSION = """permission.is_active
    AND COALESCE(to_jsonb(permission)->>'access_type', 'agreement') = 'agreement'"""


def enterprise_account_access(db: Session, user_id: str) -> str:
    is_agreement = db.execute(
        text(f"""
            SELECT EXISTS (
                SELECT 1
                FROM public.enterprise_users AS account
                JOIN public.enterprise_auth_allowlist AS permission
                    ON lower(permission.email) = lower(account.email)
                WHERE account.id = :user_id AND {AGREEMENT_PERMISSION}
            )
        """),
        {"user_id": user_id},
    ).scalar_one()
    return "agreement" if is_agreement else "individual"


def grant_enterprise_welcome_usage(db: Session, user_id: str) -> int | None:
    return db.execute(
        text("""
            INSERT INTO public.enterprise_usage_grants (user_id, source, quantity)
            SELECT account.id, 'welcome', COALESCE((to_jsonb(permission)->>'welcome_uses')::integer, 5)
            FROM public.enterprise_users AS account
            LEFT JOIN public.enterprise_auth_allowlist AS permission
              ON lower(permission.email) = lower(account.email) AND permission.is_active
            WHERE account.id = :user_id AND account.is_email_verified
              AND COALESCE(permission.access_type, 'individual') = 'individual'
            ON CONFLICT (user_id) WHERE source = 'welcome' DO NOTHING
            RETURNING quantity
        """),
        {"user_id": user_id},
    ).scalar_one_or_none()


def usage_metering_available(db: Session) -> bool:
    return bool(db.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute
            WHERE attrelid = to_regclass('public.enterprise_usage_events')
              AND attname = 'reserved_until' AND NOT attisdropped
        )
    """)).scalar_one())


def enterprise_usage_balance(db: Session, user_id: str) -> int:
    active_events = "AND (reserved_until IS NULL OR reserved_until > NOW())" if usage_metering_available(db) else ""
    return int(db.execute(
        text(f"""
            SELECT COALESCE(SUM(grant_row.quantity - COALESCE(usage.used, 0)), 0)
            FROM public.enterprise_usage_grants AS grant_row
            LEFT JOIN (
                SELECT grant_id, COUNT(*) AS used
                FROM public.enterprise_usage_events
                WHERE user_id = :user_id
                  {active_events}
                GROUP BY grant_id
            ) AS usage ON usage.grant_id = grant_row.id
            WHERE grant_row.user_id = :user_id
              AND (grant_row.expires_at IS NULL OR grant_row.expires_at > NOW())
        """),
        {"user_id": user_id},
    ).scalar_one())


def enterprise_usage_snapshot(db: Session, user_id: str) -> dict:
    access = enterprise_account_access(db, user_id)
    balance = None
    if access == "individual":
        if usage_ledger_available(db):
            balance = enterprise_usage_balance(db, user_id)
    return {
        "accessType": access,
        "usageBalance": balance,
    }



@dataclass
class UsageReservation:
    event_id: int | None = None
    consume: bool = True


def reserve_usage(db: Session, user_id: str, action: str, action_key: str) -> int | None:
    # Serialize reservations for one account, including purchases and new grants.
    verified = db.execute(text("""
        SELECT is_email_verified FROM public.enterprise_users
        WHERE id = :user_id FOR UPDATE
    """), {"user_id": user_id}).scalar_one_or_none()
    if not verified:
        raise HTTPException(403, "E-posta doğrulaması gerekli. / Email verification required.")
    if enterprise_account_access(db, user_id) == "agreement":
        return None
    if not usage_metering_available(db):
        raise HTTPException(503, "Analiz hakkı sistemi geçici olarak kullanılamıyor. / Analysis uses are temporarily unavailable.")
    params = {"user_id": user_id, "action": action, "key": action_key}
    db.execute(text("""
        DELETE FROM public.enterprise_usage_events
        WHERE user_id = :user_id AND reserved_until <= now()
    """), params)
    existing = db.execute(text("""
        SELECT reserved_until IS NOT NULL AS pending
        FROM public.enterprise_usage_events
        WHERE user_id = :user_id AND action_type = :action AND action_key = :key
    """), params).scalar_one_or_none()
    if existing is not None:
        if existing:
            raise HTTPException(409, "Bu işlem devam ediyor. / This action is in progress.")
        return None

    event_id = db.execute(text("""
        INSERT INTO public.enterprise_usage_events
            (user_id, grant_id, action_type, action_key, reserved_until)
        SELECT grant_row.user_id, grant_row.id, :action, :key, now() + interval '1 hour'
        FROM public.enterprise_usage_grants AS grant_row
        WHERE grant_row.user_id = :user_id
          AND (grant_row.expires_at IS NULL OR grant_row.expires_at > now())
          AND grant_row.quantity > (
              SELECT count(*) FROM public.enterprise_usage_events AS usage
              WHERE usage.user_id = grant_row.user_id AND usage.grant_id = grant_row.id
                AND (usage.reserved_until IS NULL OR usage.reserved_until > now())
          )
        ORDER BY grant_row.expires_at NULLS LAST, grant_row.created_at, grant_row.id
        LIMIT 1
        RETURNING id
    """), params).scalar_one_or_none()
    if event_id is None:
        raise HTTPException(402, "Analiz hakkın kalmadı. / No analysis uses remaining.")
    return int(event_id)


def commit_usage_work(db: Session, reservation: UsageReservation | None = None) -> None:
    event_id = reservation.event_id if reservation is not None else None
    if event_id is not None:
        completed = db.execute(text("""
            UPDATE public.enterprise_usage_events SET reserved_until = NULL
            WHERE id = :id AND reserved_until > clock_timestamp()
            RETURNING id
        """), {"id": event_id}).scalar_one_or_none()
        if completed is None:
            raise HTTPException(409, "Analiz isteğinin süresi doldu. / This analysis request expired.")
    db.commit()
    if reservation is not None:
        reservation.event_id = None


@contextmanager
def meter_usage(db: Session, user_id: str, action: str, action_key: str | None = None):
    # The work can commit its own progress and call external services. Reserve
    # capacity in a short, independent transaction before that work starts.
    bind = db.get_bind()
    with Session(bind=bind) as ledger, ledger.begin():
        event_id = reserve_usage(ledger, user_id, action, action_key or uuid4().hex)
    reservation = UsageReservation(event_id)
    try:
        yield reservation
    except BaseException:
        reservation.consume = False
        raise
    finally:
        if reservation.event_id is not None:
            with Session(bind=bind) as ledger:
                if reservation.consume:
                    commit_usage_work(ledger, reservation)
                else:
                    ledger.execute(text("""
                        DELETE FROM public.enterprise_usage_events
                        WHERE id = :id AND reserved_until IS NOT NULL
                    """), {"id": reservation.event_id})
                    ledger.commit()



def player_usage_key(player_ids) -> str:
    canonical = sorted({str(player_id) for player_id in player_ids})
    return sha256(json.dumps(canonical).encode()).hexdigest()


def require_player_usage(db: Session, user_id: str, action: str, player_ids) -> None:
    if enterprise_account_access(db, user_id) == "agreement":
        return
    if not usage_metering_available(db):
        raise HTTPException(503, "Analysis uses are temporarily unavailable.")
    completed = db.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM public.enterprise_usage_events
            WHERE user_id = :user_id AND action_type = :action
              AND action_key LIKE :prefix AND reserved_until IS NULL
        )
    """), {"user_id": user_id, "action": action, "prefix": player_usage_key(player_ids) + ":%"}).scalar_one()
    if not completed:
        raise HTTPException(403, "Start the analysis before requesting its commentary.")
