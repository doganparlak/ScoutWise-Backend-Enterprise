from contextlib import nullcontext
from report_module.progress import streaming_requested, stream_report, configure_progress, emit_progress
import datetime as dt
import json
import os
import re
import secrets
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict

import requests
from dotenv import load_dotenv
from player_pool_module.portraits import player_portraits
from fastapi import Body, BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query as FastAPIQuery, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.orm import Session

load_dotenv()

from api_module.enterprise_usage import (
    commit_usage_work,
    enterprise_account_access,
    enterprise_usage_snapshot,
    grant_enterprise_welcome_usage,
    is_enterprise_admin,
    meter_usage,
    player_usage_key,
    require_player_usage,
    usage_ledger_available,
)
from api_module.iyzico_sandbox import router as iyzico_sandbox_router
from api_module.paytr import router as paytr_router
from api_module.paytr_refunds import router as paytr_refunds_router
from api_module.iyzico_orders import router as iyzico_orders_router
from coach_pool_module.portraits import team_payload, with_coach_portraits
from coach_pool_module.coach_pool import CoachPoolSearchIn, CoachPoolRow, coach_filter_options, search_coaches
from coach_pool_module.reports import router as coach_reports_router
from coach_pool_module.portfolio import router as coach_portfolio_router
from coach_pool_module.analysis import router as coach_analysis_router
import coach_pool_module.comparison  # Registers the comparison endpoint on the coach router.
import coach_pool_module.tactics  # Registers the selected-period tactical identity endpoint.
import coach_pool_module.profiles  # Evidence-first attack and defence themes.
import coach_pool_module.momentum  # Selected-scope pressure and minute/event patterns.
import coach_pool_module.regional  # Coach-oriented regional ball-location distributions.
import coach_pool_module.score_flow  # Validated coach-oriented game-state timelines.
from scoutwise_pro_module.comparison_insights import ProComparisonInsightsIn, get_comparison_insights
from scoutwise_pro_module.team_fit import TeamFitIn, get_team_fit
from scoutwise_pro_module.similar_players import SimilarPlayersIn, similar_players, similarity_eligibility
from scoutwise_pro_module.discovery import DiscoveryIn, discovery_config, discover_players
from scoutwise_pro_module.squad_optimization import router as squad_router
from scoutwise_pro_module.strategy_fit import StrategyFitIn, strategy_fit
from scoutwise_pro_module.league_fit import LeagueFitIn, LeagueFitInsightsIn, league_fit_data, league_fit_insights
from api_module.database import SessionLocal, get_db
from api_module.models import (
    LoginIn,
    LoginOut,
    MatchupComparisonIn,
    MatchupComparisonOut,
    MatchupComparisonSourceOut,
    LeaguePoolFilterIn,
    LeaguePoolFilterOptionsOut,
    LeaguePoolSearchIn,
    LeaguePoolSearchRow,
    LeaguePerformanceSearchIn,
    LeaguePerformanceOptionsOut,
    LeaguePerformanceRow,
    LeagueStandingsIn,
    LeagueStandingsOut,
    LeagueInsightsIn,
    LeaguePlayerRankingsIn,
    LeagueSavedViewIn,
    MatchAnalysisOptionsIn,
    MatchAnalysisOptionsOut,
    MatchAnalysisSearchIn,
    MatchAnalysisSearchOut,
    TeamPoolSearchIn,
    TeamPoolSearchRow,
    TeamPlayedMatchRow,
    TeamAnalysisReportIn,
    TeamAnalysisReportOut,
    EnterpriseFavoriteMatchIn,
    EnterpriseFavoriteMatchOut,
    EnterpriseMatchReportOut,
    EnterpriseFavoritePlayerIn,
    EnterpriseFavoritePlayerOut,
    EnterpriseAllowlistEmailIn,
    EnterpriseDashboardNoteIn,
    EnterpriseDashboardNoteOut,
    EnterpriseDashboardNotePatchIn,
    EnterpriseDashboardReportOut,
    EnterpriseTacticBoardIn,
    EnterpriseTacticBoardOut,
    EnterprisePlayerInspectionIn,
    EnterpriseProStrategyIn,
    EnterpriseProStrategyOut,
    EnterpriseProStrategySavedIn,
    EnterpriseProStrategySavedOut,
    EnterpriseScoutingReportIn,
    EnterpriseScoutingReportOut,
    PasswordResetRequestIn,
    PlayerPoolFilterOptionsOut,
    PlayerPoolFormOut,
    PlayerPoolPotentialOut,
    PlayerPoolSearchIn,
    PlayerPoolSearchRow,
    PlayerCompSeasonAggregateIn,
    PlayerCompSeasonAggregateOut,
    PlayerCompSeasonCandidateOut,
    PlayerCompSeasonOptionsOut,
    PlayerCompSeasonRowsOut,
    PlayerCompSeasonSearchIn,
    SetNewPasswordIn,
    SignupCodeRequestIn,
    SignUpIn,
    VerifyResetIn,
    VerifySignupIn,
)
from api_module.utilities import (
    create_email_code,
    hash_pw,
    normalize_lang,
    revoke_session,
    send_email_code,
    send_enterprise_welcome_email,
    user_row_to_dict,
    verify_email_code,
    verify_pw,
    get_bearer_token,
    now_utc,
    require_auth,
    require_agreement_for_unmetered_action,
)
from player_pool_module.entity_images import ImageLookupBatch, resolve_images, enrich_player_rows
from player_pool_module.player_pool import get_player_pool_filter_options, search_players
from matchup_module.comparison import get_matchup_comparison, get_player_comparison_sources
from league_pool_module.league_pool import get_league_pool_options, search_league_pool
from team_portfolio_module.portfolio import router as team_portfolio_router, begin_report, finish_report
from team_portfolio_module.rankings import router as team_report_rankings_router
from team_portfolio_module.percentiles import router as team_report_percentiles_router
from standings_module.search import get_league_performance_options, search_league_performance
from match_analysis_module import get_fixture, get_match_filter_options, get_team_played_matches, resolve_league_id, resolve_team_id, search_fixtures, search_team_pool
from match_analysis_module.match_analysis import SportMonksError
from match_analysis_module.pre_match_report import PRE_MATCH_SCHEMA_VERSION, build_recent_squad_usage, has_recent_squad_usage
from standings_module import StandingsError, get_league_standings
from standings_module.insights import enqueue_season, request_summary, player_profile, start_worker, stop_worker
from report_module.crossing_metrics import normalize_crossing_metrics
from report_module.metric_validation import sanitize_percentages, sanitize_player_highlights
from match_report_module import MATCH_REPORT_VERSION, TEAM_ANALYSIS_REPORT_VERSION, build_team_report_attack_profile, build_team_report_defense_profile, build_team_report_metrics, build_team_report_overview, build_team_report_player_perspectives, build_team_report_regional_perspective, build_team_report_score_flow_profile, generate_match_report
from player_comp_season_module import (
    aggregate_player_seasons,
    get_player_season_rows,
    get_season_player_nationalities,
    search_season_players,
)
from tactic_board_module.tactic_board import create_tactic_board, get_tactic_board, delete_tactic_board, list_tactic_boards, update_tactic_board, search_tactic_teams
from potential_form_module.form import reveal_player_form
from potential_form_module.potential import reveal_player_potential
from report_module.report import generate_report_content, with_scouting_phase_evidence
from player_pool_module.position_labels import ensure_player_position_label_cache
from scoutwise_pro_module.inspection import inspect_player
from scoutwise_pro_module.pro import (
    delete_named_strategy,
    get_strategy,
    list_strategies,
    save_named_strategy,
    save_strategy,
)

PASSWORD_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d).{8,}$")
SESSION_TTL_DAYS = int(os.getenv("SESSION_TTL_DAYS", "30"))

MESSAGES = {
    "weak_pw": {
        "en": "Password must be at least 8 characters and include at least one letter and one number.",
        "tr": "Şifre en az 8 karakter olmalı, en az bir harf ve bir rakam içermeli.",
    },
    "email_registered": {
        "en": "Email already registered",
        "tr": "Bu e-posta zaten kayıtlı",
    },
    "no_pending_signup": {
        "en": "No pending signup for this email",
        "tr": "Bu e-posta için bekleyen kayıt bulunamadı",
    },
    "invalid_or_expired_code": {
        "en": "Invalid or expired code",
        "tr": "Kod geçersiz veya süresi dolmuş",
    },
    "invalid_credentials": {
        "en": "Invalid credentials",
        "tr": "E-posta veya şifre hatalı",
    },
    "verify_email_first": {
        "en": "Please verify your email before logging in",
        "tr": "Giriş yapmadan önce lütfen e-postanı doğrula",
    },
    "verify_reset_first": {
        "en": "Please verify your reset code before setting a new password",
        "tr": "Yeni şifre belirlemeden önce lütfen sıfırlama kodunu doğrula",
    },
    "same_pw": {
        "en": "New password must be different from your current password",
        "tr": "Yeni şifre mevcut şifrenden farklı olmalı",
    },
    "admin_only": {
        "en": "Only the ScoutWise admin can manage authorized enterprise users.",
        "tr": "Yetkili enterprise kullanıcılarını yalnızca ScoutWise admin yönetebilir.",
    },
}


def msg(key: str, lang: str | None) -> str:
    preferred = normalize_lang(lang) or "tr"
    return MESSAGES[key][preferred]


def lock_enterprise_signup_email(db: Session, email: str) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('enterprise-signup:' || lower(:email), 0))"),
        {"email": email},
    )


def check_enterprise_signup_code_interval(db: Session, email: str, language: str) -> None:
    sent_recently = db.execute(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM public.enterprise_email_verification_codes
                WHERE lower(email) = lower(:email)
                  AND created_at > NOW() - INTERVAL '30 seconds'
            )
        """),
        {"email": email},
    ).scalar_one()
    if sent_recently:
        message = (
            "Doğrulama kodunu yeniden istemeden önce 30 saniye bekle."
            if language == "tr" else "Wait 30 seconds before requesting another verification code."
        )
        raise HTTPException(status_code=429, detail=message, headers={"Retry-After": "30"})


def require_enterprise_admin(db: Session, user_id: str, accept_language: str | None = None) -> None:
    if not is_enterprise_admin(db, user_id):
        raise HTTPException(status_code=403, detail=msg("admin_only", accept_language))

app = FastAPI(title="ScoutWise Enterprise Backend")
app.include_router(squad_router)
app.include_router(iyzico_sandbox_router)
app.include_router(paytr_router)
app.include_router(paytr_refunds_router)
app.include_router(iyzico_orders_router)
from api_module.report_center import router as report_center_router
app.include_router(report_center_router)
from api_module.dashboard_workspace import router as dashboard_workspace_router, ensure_dashboard_workspace, record_ready_report_open
app.include_router(dashboard_workspace_router)
app.include_router(team_portfolio_router)
app.include_router(coach_portfolio_router)
app.include_router(coach_reports_router)
app.include_router(coach_analysis_router)
app.include_router(team_report_rankings_router)
app.include_router(team_report_percentiles_router)

origins_env = os.environ.get("CORS_ORIGINS")
origins = [origin.strip() for origin in origins_env.split(",")] if origins_env else ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def ensure_enterprise_sessions_table() -> None:
    db = SessionLocal()
    try:
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS public.enterprise_auth_allowlist (
                  id BIGSERIAL PRIMARY KEY,
                  email TEXT NOT NULL UNIQUE,
                  is_active BOOLEAN NOT NULL DEFAULT TRUE,
                  access_type TEXT NOT NULL DEFAULT 'agreement' CHECK (access_type IN ('agreement', 'individual')),
                  welcome_uses INTEGER CHECK (welcome_uses IS NULL OR (access_type = 'individual' AND welcome_uses > 0)),
                  note TEXT,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        db.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS enterprise_auth_allowlist_email_idx
                ON public.enterprise_auth_allowlist (lower(email))
                """
            )
        )
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS public.enterprise_sessions (
                  token TEXT PRIMARY KEY,
                  user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
                  language TEXT DEFAULT 'tr' CHECK (language IN ('en', 'tr')),
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  expires_at TIMESTAMPTZ NOT NULL,
                  revoked_at TIMESTAMPTZ
                )
                """
            )
        )
        db.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_enterprise_sessions_user_id
                ON public.enterprise_sessions (user_id)
                """
            )
        )
        db.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_enterprise_sessions_expires_at
                ON public.enterprise_sessions (expires_at)
                """
            )
        )
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS public.enterprise_player_pool_scouting_reports (
                  id UUID PRIMARY KEY,
                  user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
                  cache_key TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'processing',
                  language TEXT DEFAULT 'en',
                  version INTEGER NOT NULL DEFAULT 1,
                  player_name TEXT,
                  player_payload JSONB,
                  content TEXT,
                  content_json JSONB,
                  error TEXT,
                  ready_at TIMESTAMPTZ,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  UNIQUE (user_id, cache_key, language, version)
                )
                """
            )
        )
        db.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_enterprise_player_pool_scouting_reports_user
                ON public.enterprise_player_pool_scouting_reports (user_id, created_at DESC)
                """
            )
        )
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS public.enterprise_dashboard_notes (
                  id UUID PRIMARY KEY,
                  user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
                  text TEXT NOT NULL,
                  is_done BOOLEAN NOT NULL DEFAULT FALSE,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        db.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_enterprise_dashboard_notes_user
                ON public.enterprise_dashboard_notes (user_id, created_at DESC)
                """
            )
        )
        ensure_dashboard_workspace(db)
        ensure_player_position_label_cache(db)
        db.commit()
    finally:
        db.close()


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "forecastRuntimeVersion": 6, "revision": os.getenv("RENDER_GIT_COMMIT", "")[:12]}


def _dashboard_note_out(row: Any) -> EnterpriseDashboardNoteOut:
    data = row._mapping if hasattr(row, "_mapping") else row
    return EnterpriseDashboardNoteOut(
        id=str(data["id"]),
        text=data["text"],
        isDone=bool(data["is_done"]),
        createdAt=data["created_at"].isoformat() if hasattr(data["created_at"], "isoformat") else str(data["created_at"]),
        updatedAt=data["updated_at"].isoformat() if hasattr(data["updated_at"], "isoformat") else str(data["updated_at"]),
    )


def _dashboard_report_out(row: Any) -> EnterpriseDashboardReportOut:
    data = row._mapping if hasattr(row, "_mapping") else row
    player_payload = data.get("player_payload") if hasattr(data, "get") else None
    if isinstance(player_payload, str):
        try:
            player_payload = json.loads(player_payload)
        except Exception:
            player_payload = {}
    player_payload = player_payload if isinstance(player_payload, dict) else {}
    content_json = data.get("content_json") if hasattr(data, "get") else None
    if isinstance(content_json, str):
        try:
            content_json = json.loads(content_json)
        except Exception:
            content_json = {}
    content_json = content_json if isinstance(content_json, dict) else {}
    player_card = content_json.get("player_card")
    player_card = player_card if isinstance(player_card, dict) else {}

    position_counts = (
        player_payload.get("positionCounts")
        or player_payload.get("position_counts")
        or player_card.get("position_counts")
        or player_card.get("positionCounts")
        or {}
    )
    position_counts = position_counts if isinstance(position_counts, dict) else {}
    position_names_seen = (
        player_payload.get("positionNamesSeen")
        or player_payload.get("position_names_seen")
        or player_card.get("position_names_seen")
        or player_card.get("positionNamesSeen")
        or []
    )
    position_names_seen = position_names_seen if isinstance(position_names_seen, list) else []
    roles = player_payload.get("roles") or player_card.get("roles") or []
    roles = roles if isinstance(roles, list) else []
    return EnterpriseDashboardReportOut(
        id=str(data["id"]),
        playerName=data.get("player_name") or player_payload.get("name") or player_card.get("name"),
        playerTeam=player_payload.get("team") or player_card.get("team"),
        team=player_payload.get("team") or player_card.get("team"),
        league=player_payload.get("league") or player_card.get("league"),
        nationality=player_payload.get("nationality") or player_card.get("nationality") or player_card.get("country"),
        age=player_payload.get("age") or player_card.get("age"),
        gender=player_payload.get("gender") or player_card.get("gender"),
        height=player_payload.get("height") or player_card.get("height"),
        weight=player_payload.get("weight") or player_card.get("weight"),
        potential=player_payload.get("potential") or player_card.get("potential"),
        form=player_payload.get("form") or player_card.get("form"),
        roles=roles,
        positionCounts=position_counts,
        positionCountTotal=(
            player_payload.get("positionCountTotal")
            or player_payload.get("position_count_total")
            or player_card.get("position_count_total")
            or player_card.get("positionCountTotal")
            or 0
        ),
        positionNamesSeen=position_names_seen,
        primaryPositionCode=(
            player_payload.get("primaryPositionCode")
            or player_payload.get("primary_position_code")
            or player_card.get("primary_position_code")
            or player_card.get("primaryPositionCode")
        ),
        status=data["status"],
        language=data.get("language") or "en",
        version=int(data.get("version") or 1),
        createdAt=data["created_at"].isoformat() if hasattr(data["created_at"], "isoformat") else str(data["created_at"]),
        updatedAt=data["updated_at"].isoformat() if hasattr(data["updated_at"], "isoformat") else str(data["updated_at"]),
        readyAt=(data["ready_at"].isoformat() if data.get("ready_at") is not None and hasattr(data["ready_at"], "isoformat") else (str(data["ready_at"]) if data.get("ready_at") is not None else None)),
    )


def _dashboard_report_player_image(
    db: Session,
    player_payload: Dict[str, Any],
    player_card: Dict[str, Any],
) -> str | None:
    existing = str(
        player_payload.get("imageUrl")
        or player_payload.get("image_url")
        or player_card.get("imageUrl")
        or player_card.get("image_url")
        or ""
    ).strip()
    if "placeholder" in existing.lower():
        existing = ""

    sportmonks_player_id = _metadata_int(
        {
            "player_id": (
                player_payload.get("sportmonksPlayerId")
                or player_payload.get("sportmonks_player_id")
                or player_payload.get("player_id")
                or player_card.get("sportmonksPlayerId")
                or player_card.get("player_id")
            )
        },
        "player_id",
    )
    player_name = str(
        player_payload.get("name") or player_card.get("name") or ""
    ).strip()
    row = db.execute(
        text(
            """
            SELECT image.image_url
            FROM enterprise_player_portraits image
            WHERE image.image_status = 'available'
              AND (
                (
                  :sportmonks_player_id IS NOT NULL
                  AND image.player_id = :sportmonks_player_id
                )
                OR (
                  :sportmonks_player_id IS NULL
                  AND translate(
                    lower(COALESCE(image.player_name, '')),
                    'áàâäãåçćčéèêëíìîïñóòôöõúùûüýÿžšđğışöüç',
                    'aaaaaaccceeeeiiiinooooouuuuyyzsdgisouc'
                  ) = translate(
                    lower(:player_name),
                    'áàâäãåçćčéèêëíìîïñóòôöõúùûüýÿžšđğışöüç',
                    'aaaaaaccceeeeiiiinooooouuuuyyzsdgisouc'
                  )
                )
              )
            ORDER BY
              CASE
                WHEN :sportmonks_player_id IS NOT NULL
                 AND image.player_id = :sportmonks_player_id
                THEN 0
                ELSE 1
              END
            LIMIT 1
            """
        ),
        {"sportmonks_player_id": sportmonks_player_id, "player_name": player_name},
    ).mappings().first()
    return str(row["image_url"]).strip() if row and row.get("image_url") else (existing or None)


@app.get("/dashboard/notes", response_model=list[EnterpriseDashboardNoteOut])
def list_enterprise_dashboard_notes(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text(
            """
            SELECT id, text, is_done, created_at, updated_at
            FROM enterprise_dashboard_notes
            WHERE user_id = :user_id
            ORDER BY created_at DESC
            """
        ),
        {"user_id": user_id},
    ).fetchall()
    return [_dashboard_note_out(row) for row in rows]


@app.post("/dashboard/notes", response_model=EnterpriseDashboardNoteOut)
def create_enterprise_dashboard_note(
    payload: EnterpriseDashboardNoteIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    note_id = str(uuid.uuid4())
    row = db.execute(
        text(
            """
            INSERT INTO enterprise_dashboard_notes (id, user_id, text)
            VALUES (:id, :user_id, :text)
            RETURNING id, text, is_done, created_at, updated_at
            """
        ),
        {"id": note_id, "user_id": user_id, "text": payload.text.strip()},
    ).fetchone()
    db.commit()
    return _dashboard_note_out(row)


@app.patch("/dashboard/notes/{note_id}", response_model=EnterpriseDashboardNoteOut)
def update_enterprise_dashboard_note(
    note_id: str,
    payload: EnterpriseDashboardNotePatchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    existing = db.execute(
        text("SELECT id FROM enterprise_dashboard_notes WHERE id = :id AND user_id = :user_id"),
        {"id": note_id, "user_id": user_id},
    ).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Note not found")

    updates: Dict[str, Any] = {}
    if payload.text is not None:
        updates["text"] = payload.text.strip()
    if payload.isDone is not None:
        updates["is_done"] = payload.isDone
    if not updates:
        row = db.execute(
            text("SELECT id, text, is_done, created_at, updated_at FROM enterprise_dashboard_notes WHERE id = :id"),
            {"id": note_id},
        ).fetchone()
        return _dashboard_note_out(row)

    set_sql = ", ".join(f"{key} = :{key}" for key in updates)
    row = db.execute(
        text(
            f"""
            UPDATE enterprise_dashboard_notes
            SET {set_sql}, updated_at = NOW()
            WHERE id = :id AND user_id = :user_id
            RETURNING id, text, is_done, created_at, updated_at
            """
        ),
        {**updates, "id": note_id, "user_id": user_id},
    ).fetchone()
    db.commit()
    return _dashboard_note_out(row)


@app.delete("/dashboard/notes/{note_id}", status_code=204)
def delete_enterprise_dashboard_note(
    note_id: str,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    db.execute(
        text("DELETE FROM enterprise_dashboard_notes WHERE id = :id AND user_id = :user_id"),
        {"id": note_id, "user_id": user_id},
    )
    db.commit()
    return Response(status_code=204)


@app.get("/dashboard/reports", response_model=list[EnterpriseDashboardReportOut])
def list_enterprise_dashboard_reports(
    limit: int = FastAPIQuery(default=12, ge=1, le=50),
    offset: int = FastAPIQuery(default=0, ge=0),
    ready_only: bool = False,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text(
            """
            SELECT id, player_name, player_payload, content_json, status, language, version, ready_at, created_at, updated_at
            FROM enterprise_player_pool_scouting_reports
            WHERE user_id = :user_id
              AND (:ready_only = FALSE OR status = 'ready')
            ORDER BY updated_at DESC, id DESC
            LIMIT :limit OFFSET :offset
            """
        ),
        {"user_id": user_id, "limit": limit, "offset": offset, "ready_only": ready_only},
    ).fetchall()
    return [_dashboard_report_out(row) for row in rows]


@app.get("/dashboard/reports/{report_id}", response_model=EnterpriseScoutingReportOut)
def get_enterprise_dashboard_report(
    report_id: str,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = db.execute(
        text(
            """
            SELECT id, cache_key, status, content, content_json, player_payload, language, version
            FROM enterprise_player_pool_scouting_reports
            WHERE id = :report_id
              AND user_id = :user_id
            LIMIT 1
            """
        ),
        {"report_id": report_id, "user_id": user_id},
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Report not found")
    content_json = dict(row.get("content_json") or {})
    player_payload = dict(row.get("player_payload") or {})
    player_card = dict(content_json.get("player_card") or {})
    image_url = _dashboard_report_player_image(db, player_payload, player_card)
    if image_url:
        player_card["image_url"] = image_url
        player_card["imageUrl"] = image_url
        content_json["player_card"] = player_card
    if row["status"] == "ready":
        record_ready_report_open(db,user_id,"player",report_id)
    return {
        "favorite_player_id": str(row.get("cache_key") or row["id"]),
        "status": row["status"],
        "content": row["content"],
        "content_json": with_scouting_phase_evidence(sanitize_percentages(normalize_crossing_metrics(content_json))),
        "language": row.get("language") or "en",
        "version": int(row.get("version") or 1),
    }


@app.get("/dashboard/match-reports")
def list_enterprise_dashboard_match_reports(
    limit: int = FastAPIQuery(default=12, ge=1, le=50),
    offset: int = FastAPIQuery(default=0, ge=0),
    report_type: str = FastAPIQuery(default="post_match", pattern="^(pre_match|post_match)$"),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text(
            """
            SELECT id, fixture_id, fixture_payload, report_status,
                   report_ready_at, created_at, updated_at
            FROM enterprise_favorite_matches
            WHERE user_id = :user_id
              AND COALESCE(report_type, 'post_match') = :report_type
              AND report_status = 'ready'
              AND report_content IS NOT NULL
            ORDER BY report_ready_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT :limit OFFSET :offset
            """
        ),
        {"user_id": user_id, "limit": limit, "offset": offset, "report_type": report_type},
    ).mappings().all()
    return [
        {
            "favoriteId": str(row["id"]),
            "fixtureId": int(row["fixture_id"]),
            "fixture": dict(row["fixture_payload"] or {}),
            "status": row["report_status"],
            "readyAt": row["report_ready_at"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        for row in rows
    ]


@app.get("/pro/strategy", response_model=EnterpriseProStrategyOut)
def pro_strategy_get(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return get_strategy(db, user_id)


@app.put("/pro/strategy", response_model=EnterpriseProStrategyOut)
def pro_strategy_put(
    payload: EnterpriseProStrategyIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return save_strategy(db, user_id, payload)


@app.get("/pro/strategies", response_model=list[EnterpriseProStrategySavedOut])
def pro_strategies_list(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return list_strategies(db, user_id)


@app.post("/pro/strategies", response_model=EnterpriseProStrategySavedOut)
def pro_strategies_save(
    payload: EnterpriseProStrategySavedIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return save_named_strategy(db, user_id, payload)


@app.delete("/pro/strategies/{strategy_id}")
def pro_strategies_delete(
    strategy_id: str,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    delete_named_strategy(db, user_id, strategy_id)
    return Response(status_code=204)


@app.get("/scouting-reports/players/{player_id}/percentiles")
def enterprise_report_player_percentiles(player_id: int, include_scopes: bool = False, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    """Refresh modal benchmarks by provider identity without regenerating AI text."""
    if player_id <= 0:
        raise HTTPException(status_code=422, detail="Invalid player ID")
    from report_module.percentiles import build_domestic_percentiles
    metadata = db.execute(text("""SELECT metadata FROM player_data
        WHERE (CASE WHEN (metadata->>'player_id') ~ '^[0-9]+([.]0+)?$'
                    THEN trunc((metadata->>'player_id')::numeric)::text
                    ELSE NULL END) = CAST(:player_id AS text) LIMIT 1"""),
        {'player_id': player_id}).scalar()
    return build_domestic_percentiles(db, metadata or {'player_id': player_id}, include_scopes=include_scopes)


@app.post("/pro/players/tactical-roles")
def squad_tactical_roles(player_ids: list[int] = Body(..., min_length=1, max_length=100),
                         user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from scoutwise_pro_module.team_fit import eligible_roles, team_role_profiles
    ids = list(dict.fromkeys(player_ids))
    if not ids or len(ids) > 100 or any(i <= 0 or i > 2**53 - 1 for i in ids):
        raise HTTPException(status_code=422, detail="Invalid squad")
    rows = db.execute(text("""
        SELECT split_part(metadata->>'player_id', '.', 1) AS pid,
               metadata->'position_counts' AS counts, metadata->>'primary_position_code' AS code
        FROM player_data WHERE metadata->>'player_id' ~ '^[0-9]+([.]0+)?$'
        AND split_part(metadata->>'player_id', '.', 1) = ANY(CAST(:ids AS text[]))
        ORDER BY id
    """), {"ids": [str(i) for i in ids]})
    positions = {}
    for pid, counts, code in rows:
        if int(pid) not in positions:
            positions[int(pid)] = eligible_roles({"position_counts": counts, "primary_position_code": code})
    result = team_role_profiles(db, ids[0], positions.get(ids[0], {}),
                                [{"playerId": i, "roles": positions.get(i, {})} for i in ids[1:]])
    return {"categories": result["categories"], "players": {**result["peers"], str(ids[0]): result["candidate"]}}


@app.get("/pro/players/{player_id}/tactical-roles")
def pro_player_tactical_roles(player_id: int, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    """Use the provider ID shared by player profiles and archived scouting reports."""
    from scoutwise_pro_module.team_fit import eligible_roles, team_role_profiles
    metadata = db.execute(text("""SELECT metadata FROM player_data
        WHERE (CASE WHEN (metadata->>'player_id') ~ '^[0-9]+([.]0+)?$'
                    THEN trunc((metadata->>'player_id')::numeric)::text
                    ELSE NULL END) = CAST(:player_id AS text) LIMIT 1"""),
        {'player_id': player_id}).scalar()
    roles = eligible_roles(metadata or {})
    if not roles:
        return {"roles": [], "categories": []}
    profiles = team_role_profiles(db, player_id, roles, [])
    return {"roles": profiles["candidate"], "categories": profiles["categories"]}


@app.get("/pro/players/{player_id}/percentiles")
def pro_player_percentiles(player_id: int, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from scoutwise_pro_module.pro import get_player_percentiles
    return get_player_percentiles(db, player_id)


@app.get("/pro/discovery/config")
def pro_discovery_config(user_id: str = Depends(require_auth)):
    return discovery_config()


@app.post("/pro/similar-players/eligibility")
def pro_similarity_eligibility(payload: SimilarPlayersIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    return similarity_eligibility(db, payload)


@app.post("/pro/similar-players")
def pro_similar_players(payload: SimilarPlayersIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    # Only the unfiltered three-player preview is free.
    if payload.preview and payload.filters.model_dump(exclude_defaults=True):
        raise HTTPException(status_code=422, detail="preview_filters_not_supported")
    with nullcontext() if payload.preview else meter_usage(db, user_id, "similar_players"):
        result = similar_players(db, payload)
        enrich_player_rows(db, [match["player"] for match in result["players"]])
        return result


@app.post("/pro/discovery")
def pro_discovery(payload: DiscoveryIn, user_id: str = Depends(require_auth), accept_language: str | None = Header(default=None), db: Session = Depends(get_db)):
    with meter_usage(db, user_id, "player_discovery") as usage:
        result = discover_players(db, user_id, payload, accept_language)
        enrich_player_rows(db, result["players"])
        usage.consume = bool(result["players"])
        return result


@app.post("/pro/strategy-fit")
def pro_strategy_fit(request: Request, payload: StrategyFitIn, user_id: str = Depends(require_auth),
                     accept_language: str | None = Header(default=None), db: Session = Depends(get_db)):
    from player_pool_module.portraits import resolve_players

    def run(session):
        with meter_usage(session, user_id, "strategy_fit"):
            configure_progress()
            result = strategy_fit(session, user_id, payload, accept_language)
            return resolve_players(session, result)

    return stream_report(run) if streaming_requested(request) else run(db)


@app.post("/pro/league-fit/data")
@player_portraits
def pro_league_fit_data(payload: LeagueFitIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    return league_fit_data(db, payload, cache_owner=str(user_id))


@app.post("/pro/league-fit")
def pro_league_fit(request: Request, payload: LeagueFitInsightsIn, user_id: str = Depends(require_auth),
                   accept_language: str | None = Header(default=None), db: Session = Depends(get_db)):
    from player_pool_module.portraits import resolve_players

    def run(session):
        with meter_usage(session, user_id, "league_fit"):
            configure_progress()
            result = league_fit_insights(session, payload, accept_language, cache_owner=str(user_id))
            return resolve_players(session, result)

    return stream_report(run) if streaming_requested(request) else run(db)


@app.post("/pro/team-fit")
def pro_team_fit(
    request: Request,
    payload: TeamFitIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    from player_pool_module.portraits import resolve_players

    def run(session):
        with meter_usage(session, user_id, "team_fit"):
            configure_progress()
            result = get_team_fit(session, payload, accept_language, cache_owner=str(user_id))
            return resolve_players(session, result)

    return stream_report(run) if streaming_requested(request) else run(db)


@app.post("/pro/comparison-insights")
def pro_comparison_insights(
    payload: ProComparisonInsightsIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    action = "player_inspection" if len(payload.playerIds) == 1 else "player_comparison"
    require_player_usage(db, user_id, action, payload.playerIds)
    return get_comparison_insights(db, payload, accept_language, user_id=user_id)


@app.post("/pro/chat", include_in_schema=False)  # Older selected-player clients only.
@app.post("/pro/players/inspect")
def pro_player_inspection(
    payload: EnterprisePlayerInspectionIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    key = f"{player_usage_key([payload.selected_player_id])}:{uuid.uuid4().hex}"
    with meter_usage(db, user_id, "player_inspection", key) as usage:
        result = inspect_player(db, payload.selected_player_id, accept_language)
        usage.consume = bool(result.get("data", {}).get("players"))
        return result


# The typed Web client must fail closed on older servers that ignore accessType.
@app.post("/admin/enterprise-auth-allowlist/invite")
@app.post("/admin/enterprise-auth-allowlist")
def add_enterprise_auth_allowlist_email(
    payload: EnterpriseAllowlistEmailIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    require_enterprise_admin(db, user_id, accept_language)
    email = payload.email.strip().lower()
    if payload.welcomeUses is not None and payload.accessType != "individual":
        raise HTTPException(422, "Başlangıç hakkı yalnızca bireysel davetler içindir. / Individual invitations only.")
    lock_enterprise_signup_email(db, email)
    if not db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_attribute
                       WHERE attrelid = 'public.enterprise_auth_allowlist'::regclass
                         AND attname = 'welcome_uses' AND NOT attisdropped)
    """)).scalar_one():
        raise HTTPException(503, "Davet sistemi güncelleniyor. / Invitation service is being upgraded.")
    existing = db.execute(text("""
        SELECT access_type, is_active, welcome_uses FROM public.enterprise_auth_allowlist
        WHERE lower(email) = :email FOR UPDATE
    """), {"email": email}).mappings().one_or_none()
    verified = db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM public.enterprise_users
                       WHERE lower(email) = :email AND is_email_verified)
    """), {"email": email}).scalar_one()
    # Re-invites preserve access, including requests from older clients.
    current = existing["access_type"] if existing else None
    if verified and (not existing or not existing["is_active"]):
        current = "individual"
    requested = payload.accessType or current or "agreement"
    if current and requested != current and (verified or requested == "agreement"):
        raise HTTPException(409, "Davetle erişim türü değiştirilemez. / Cannot change this access type by invitation.")
    # Keep omitted amounts on legacy re-invites. Never modify an existing account's allocation.
    uses = existing["welcome_uses"] if existing and requested == "individual" else None
    if not verified and payload.welcomeUses is not None:
        uses = payload.welcomeUses
    row = db.execute(text("""
        INSERT INTO public.enterprise_auth_allowlist AS invite (email, is_active, note, access_type, welcome_uses)
        VALUES (:email, TRUE, COALESCE(:note, 'Added from enterprise portal admin'), :access, :uses)
        ON CONFLICT (lower(email)) DO UPDATE
        SET is_active = TRUE, note = COALESCE(:note, invite.note),
            access_type = EXCLUDED.access_type, welcome_uses = EXCLUDED.welcome_uses, updated_at = NOW()
        RETURNING email, is_active, access_type
    """), {"email": email, "note": payload.note, "access": requested, "uses": uses}).mappings().one()
    db.commit()
    return {
        "ok": True, "email": row["email"], "isActive": row["is_active"], "accessType": row["access_type"],
        "welcomeUses": (uses or 5) if requested == "individual" and not verified else None,
    }


@app.post("/auth/signup")
def signup(
    payload: SignUpIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    email_norm = payload.email.strip()
    preferred = normalize_lang(payload.uiLanguage) or normalize_lang(accept_language) or "tr"

    if not PASSWORD_RE.match(payload.password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg("weak_pw", preferred),
        )

    lock_enterprise_signup_email(db, email_norm)
    existing = db.execute(
        text(
            """
            SELECT id, is_email_verified
            FROM enterprise_users
            WHERE lower(email) = lower(:email)
            """
        ),
        {"email": email_norm},
    ).mappings().first()

    if existing and existing["is_email_verified"]:
        raise HTTPException(status_code=400, detail=msg("email_registered", preferred))

    check_enterprise_signup_code_interval(db, email_norm, preferred)
    password_hash = hash_pw(payload.password)
    user_id = None

    if existing:
        db.execute(
            text(
                """
                UPDATE enterprise_users
                SET password_hash = :password_hash,
                    ui_language = :ui_language,
                    updated_at = NOW()
                WHERE id = :id
                """
            ),
            {
                "id": existing["id"],
                "password_hash": password_hash,
                "ui_language": preferred,
            },
        )
        user_id = str(existing["id"])
    else:
        inserted = db.execute(
            text(
                """
                INSERT INTO enterprise_users (email, password_hash, ui_language, is_email_verified)
                VALUES (:email, :password_hash, :ui_language, FALSE)
                RETURNING id
                """
            ),
            {
                "email": email_norm,
                "password_hash": password_hash,
                "ui_language": preferred,
            },
        ).mappings().first()
        user_id = str(inserted["id"])

    code = create_email_code(db, user_id=user_id, email=email_norm, purpose="signup")
    send_email_code(email_norm, code, mail_type="signup", lang=preferred)
    return {"ok": True, "verificationRequired": True, "codeSent": True}


@app.post("/auth/request_signup_code")
def request_signup_code(
    body: SignupCodeRequestIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    email = body.email.strip()
    preferred = normalize_lang(accept_language) or "tr"

    lock_enterprise_signup_email(db, email)
    row = db.execute(
        text(
            """
            SELECT id, ui_language, is_email_verified
            FROM enterprise_users
            WHERE lower(email) = lower(:email)
            """
        ),
        {"email": email},
    ).mappings().first()

    if not row:
        raise HTTPException(status_code=400, detail=msg("no_pending_signup", preferred))
    if row["is_email_verified"]:
        return {"ok": True}

    preferred = normalize_lang(accept_language) or normalize_lang(row["ui_language"]) or "tr"
    check_enterprise_signup_code_interval(db, email, preferred)
    code = create_email_code(db, user_id=str(row["id"]), email=email, purpose="signup")
    send_email_code(email, code, mail_type="signup", lang=preferred)
    return {"ok": True}


@app.post("/auth/verify_signup_code")
def verify_signup_code(
    body: VerifySignupIn,
    background_tasks: BackgroundTasks,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    email = body.email.strip()
    lock_enterprise_signup_email(db, email)
    user_id = verify_email_code(db, email=email, code=body.code.strip(), purpose="signup")
    if not user_id:
        raise HTTPException(status_code=400, detail=msg("invalid_or_expired_code", accept_language))

    first_verification = db.execute(
        text(
            """
            UPDATE enterprise_users
            SET is_email_verified = TRUE,
                updated_at = NOW()
            WHERE id = :id AND is_email_verified IS NOT TRUE
            RETURNING id
            """
        ),
        {"id": user_id},
    ).scalar_one_or_none() is not None
    welcome_uses = None
    if first_verification and enterprise_account_access(db, user_id) == "individual":
        if not usage_ledger_available(db):
            raise HTTPException(503, "Analiz hakları geçici olarak kullanılamıyor. / Analysis uses unavailable.")
        welcome_uses = grant_enterprise_welcome_usage(db, user_id)
    db.commit()

    row = db.execute(
        text("SELECT * FROM enterprise_users WHERE id = :id"),
        {"id": user_id},
    ).mappings().first()

    token = secrets.token_urlsafe(32)
    expires_at = now_utc() + dt.timedelta(days=SESSION_TTL_DAYS)
    db.execute(
        text(
            """
            INSERT INTO enterprise_sessions (token, user_id, language, created_at, expires_at)
            VALUES (:token, :user_id, :language, NOW(), :expires_at)
            """
        ),
        {
            "token": token,
            "user_id": row["id"],
            "language": row["ui_language"] or "tr",
            "expires_at": expires_at,
        },
    )
    db.commit()
    if first_verification:
        background_tasks.add_task(
            send_enterprise_welcome_email, row["email"], row["ui_language"] or accept_language
        )
    return {"token": token, "welcomeUses": welcome_uses,
            "user": {**user_row_to_dict(row), **enterprise_usage_snapshot(db, user_id)}}




@app.get("/auth/me", response_model=LoginOut)
def auth_me(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = db.execute(
        text("SELECT * FROM enterprise_users WHERE id = :id"),
        {"id": user_id},
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid token")
    return {"token": "", "user": {**user_row_to_dict(row), **enterprise_usage_snapshot(db, user_id)}}

@app.post("/auth/request_reset")
def request_reset(
    body: PasswordResetRequestIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    email = body.email.strip()
    preferred = normalize_lang(accept_language) or "tr"

    row = db.execute(
        text(
            """
            SELECT id, ui_language
            FROM enterprise_users
            WHERE lower(email) = lower(:email)
              AND is_email_verified = TRUE
            """
        ),
        {"email": email},
    ).mappings().first()

    if row:
        preferred = normalize_lang(accept_language) or normalize_lang(row["ui_language"]) or "tr"
        code = create_email_code(db, user_id=str(row["id"]), email=email, purpose="reset")
        send_email_code(email, code, mail_type="reset", lang=preferred)

    return {"ok": True}


@app.post("/auth/verify_reset")
def verify_reset(
    body: VerifyResetIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    user_id = verify_email_code(db, email=body.email.strip(), code=body.code.strip(), purpose="reset")
    if not user_id:
        raise HTTPException(status_code=400, detail=msg("invalid_or_expired_code", accept_language))
    return {"ok": True}


@app.post("/auth/set_new_password")
def set_new_password(
    body: SetNewPasswordIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    if not PASSWORD_RE.match(body.new_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg("weak_pw", accept_language),
        )

    email = body.email.strip()
    row = db.execute(
        text(
            """
            SELECT id, password_hash
            FROM enterprise_users
            WHERE lower(email) = lower(:email)
              AND is_email_verified = TRUE
            """
        ),
        {"email": email},
    ).mappings().first()

    if not row:
        return {"ok": True}

    reset_was_verified = db.execute(
        text(
            """
            SELECT 1
            FROM enterprise_password_reset_codes
            WHERE lower(email) = lower(:email)
              AND user_id = :user_id
              AND consumed_at IS NOT NULL
              AND consumed_at > NOW() - INTERVAL '10 minutes'
            ORDER BY consumed_at DESC
            LIMIT 1
            """
        ),
        {"email": email, "user_id": row["id"]},
    ).first()

    if not reset_was_verified:
        raise HTTPException(status_code=403, detail=msg("verify_reset_first", accept_language))

    new_hash = hash_pw(body.new_password)
    if verify_pw(body.new_password, row["password_hash"]):
        raise HTTPException(status_code=400, detail=msg("same_pw", accept_language))

    db.execute(
        text(
            """
            UPDATE enterprise_users
            SET password_hash = :password_hash,
                updated_at = NOW()
            WHERE id = :id
            """
        ),
        {"password_hash": new_hash, "id": row["id"]},
    )
    db.execute(text("DELETE FROM enterprise_sessions WHERE user_id = :id"), {"id": row["id"]})
    db.execute(
        text(
            """
            UPDATE enterprise_password_reset_codes
            SET consumed_at = NOW()
            WHERE lower(email) = lower(:email)
              AND user_id = :user_id
            """
        ),
        {"email": email, "user_id": row["id"]},
    )
    db.commit()
    return {"ok": True}


@app.post("/auth/login", response_model=LoginOut)
def login(
    payload: LoginIn,
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    row = db.execute(
        text(
            """
            SELECT *
            FROM enterprise_users
            WHERE lower(email) = lower(:email)
            """
        ),
        {"email": payload.email.strip()},
    ).mappings().first()

    preferred = normalize_lang(payload.uiLanguage) or normalize_lang(accept_language) or "tr"

    if not row or not verify_pw(payload.password, row["password_hash"]):
        raise HTTPException(status_code=400, detail=msg("invalid_credentials", preferred))

    if not row["is_email_verified"]:
        raise HTTPException(status_code=403, detail=msg("verify_email_first", preferred))

    if preferred:
        db.execute(
            text("UPDATE enterprise_users SET ui_language = :lang WHERE id = :id"),
            {"lang": preferred, "id": row["id"]},
        )
        db.commit()

    row = db.execute(
        text("SELECT * FROM enterprise_users WHERE id = :id"),
        {"id": row["id"]},
    ).mappings().first()

    token = secrets.token_urlsafe(32)
    expires_at = now_utc() + dt.timedelta(days=SESSION_TTL_DAYS)
    db.execute(
        text(
            """
            INSERT INTO enterprise_sessions (token, user_id, language, created_at, expires_at)
            VALUES (:token, :user_id, :language, NOW(), :expires_at)
            """
        ),
        {
            "token": token,
            "user_id": row["id"],
            "language": row["ui_language"] or "tr",
            "expires_at": expires_at,
        },
    )
    db.commit()

    return {"token": token, "user": {**user_row_to_dict(row), **enterprise_usage_snapshot(db, str(row["id"]))}}


@app.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(authorization: str | None = Header(None), db: Session = Depends(get_db)):
    try:
        token = get_bearer_token(authorization)
    except HTTPException:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    revoke_session(db, token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _metadata_text(metadata: Dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = metadata.get(key)
        if value is None:
            continue
        text_value = str(value).strip()
        if text_value:
            return text_value
    return None


def _metadata_int(metadata: Dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = metadata.get(key)
        if value is None or value == "":
            continue
        try:
            return int(float(str(value)))
        except (TypeError, ValueError):
            continue
    return None


def _metadata_bool(metadata: Dict[str, Any], *keys: str) -> bool | None:
    for key in keys:
        value = metadata.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    return None


def _metadata_roles(metadata: Dict[str, Any]) -> list[str]:
    roles: list[str] = []

    def add_role(value: Any) -> None:
        role = str(value or "").strip()
        if role and role not in roles:
            roles.append(role)

    for key in ("roles", "positions", "position_names_seen"):
        raw_roles = metadata.get(key)
        if isinstance(raw_roles, list):
            for role in raw_roles:
                add_role(role)

    position_counts = metadata.get("position_counts")
    if isinstance(position_counts, dict):
        for role in position_counts.keys():
            add_role(role)

    add_role(metadata.get("primary_position_code"))
    add_role(_metadata_text(metadata, "position_name", "position", "role"))
    return roles


def _favorite_out(row: Any) -> EnterpriseFavoritePlayerOut:
    data = row._mapping if hasattr(row, "_mapping") else row
    roles_raw = data.get("roles_json") or []
    if isinstance(roles_raw, str):
        try:
            roles_raw = json.loads(roles_raw)
        except json.JSONDecodeError:
            roles_raw = []

    position_counts_raw = data.get("position_counts") or {}
    if isinstance(position_counts_raw, str):
        try:
            position_counts_raw = json.loads(position_counts_raw)
        except json.JSONDecodeError:
            position_counts_raw = {}
    position_counts = {
        str(role): int(count)
        for role, count in (position_counts_raw.items() if isinstance(position_counts_raw, dict) else [])
        if str(role).strip() and isinstance(count, (int, float)) and int(count) > 0
    }
    position_counts = dict(sorted(position_counts.items(), key=lambda item: (-item[1], item[0])))

    position_names_raw = data.get("position_names_seen") or []
    if isinstance(position_names_raw, str):
        try:
            position_names_raw = json.loads(position_names_raw)
        except json.JSONDecodeError:
            position_names_raw = []
    position_names_seen = [str(role).strip() for role in position_names_raw if str(role).strip()] if isinstance(position_names_raw, list) else []
    if not position_names_seen:
        position_names_seen = list(position_counts.keys())

    position_count_total = data.get("position_count_total")
    if position_count_total is None:
        position_count_total = sum(position_counts.values())

    return EnterpriseFavoritePlayerOut(
        id=str(data["id"]),
        playerId=_metadata_int({"player_id": data.get("player_id")}, "player_id"),
        clubPlayerId=data.get("club_player_id"),
        performanceMetadata=data.get("performance_metadata") or {},
        imageUrl=data.get("image_url"),
        name=data["name"],
        nationality=data.get("nationality"),
        age=data.get("age"),
        potential=data.get("potential"),
        form=data.get("form"),
        gender=data.get("gender"),
        height=data.get("height"),
        weight=data.get("weight"),
        team=data.get("team"),
        league=data.get("league"),
        leagueCountry=data.get("league_country_name"),
        roles=[str(role) for role in roles_raw if str(role).strip()],
        positionCounts=position_counts,
        positionCountTotal=int(position_count_total or 0),
        positionNamesSeen=position_names_seen,
        primaryPositionCode=data.get("primary_position_code") or (position_names_seen[0] if position_names_seen else None),
        isOnLoan=data.get("is_on_loan"),
        contractTeamId=data.get("contract_team_id"),
        contractTeamName=data.get("contract_team_name"),
        loanEndDate=data.get("loan_end_date"),
        contractEndDate=data.get("contract_end_date"),
        endDate=data.get("end_date"),
    )


# Try indexed provider/row IDs before scanning name fallbacks. Keep the
# existing identity guards and priority; only execute a fallback on a miss.
FAVORITE_PLAYER_DATA_IDENTITY_JOIN = """
LEFT JOIN LATERAL (
  WITH by_provider AS MATERIALIZED (
    SELECT current_pd.id, current_pd.metadata
    FROM player_data current_pd
    WHERE (CASE WHEN (current_pd.metadata->>'player_id') ~ '^[0-9]+([.]0+)?$' THEN trunc((current_pd.metadata->>'player_id')::numeric)::text ELSE NULL END) = (CASE WHEN COALESCE(efp.player_id, '') ~ '^[0-9]+([.]0+)?$' THEN trunc((efp.player_id)::numeric)::text ELSE NULL END)
      AND lower(COALESCE(current_pd.metadata->>'player_name', current_pd.metadata->>'name', '')) = lower(COALESCE(efp.name, ''))
    AND (COALESCE(efp.nationality, '') = '' OR lower(COALESCE(current_pd.metadata->>'nationality_name', current_pd.metadata->>'nationality', '')) = lower(COALESCE(efp.nationality, '')))
    LIMIT 1
  ), by_saved_row AS MATERIALIZED (
    SELECT current_pd.id, current_pd.metadata
    FROM player_data current_pd
    WHERE NOT EXISTS (SELECT 1 FROM by_provider)
      AND current_pd.id = efp.club_player_id
      AND lower(COALESCE(current_pd.metadata->>'player_name', current_pd.metadata->>'name', '')) = lower(COALESCE(efp.name, ''))
    AND (COALESCE(efp.nationality, '') = '' OR lower(COALESCE(current_pd.metadata->>'nationality_name', current_pd.metadata->>'nationality', '')) = lower(COALESCE(efp.nationality, '')))
    LIMIT 1
  )
  SELECT * FROM by_provider
  UNION ALL
  SELECT * FROM by_saved_row
  UNION ALL
  (SELECT current_pd.id, current_pd.metadata
   FROM player_data current_pd
   WHERE NOT EXISTS (SELECT 1 FROM by_provider)
     AND NOT EXISTS (SELECT 1 FROM by_saved_row)
     AND lower(COALESCE(current_pd.metadata->>'player_name', current_pd.metadata->>'name', '')) = lower(COALESCE(efp.name, ''))
    AND (COALESCE(efp.nationality, '') = '' OR lower(COALESCE(current_pd.metadata->>'nationality_name', current_pd.metadata->>'nationality', '')) = lower(COALESCE(efp.nationality, '')))
     AND (COALESCE(efp.team, '') = '' OR lower(COALESCE(current_pd.metadata->>'team_name', current_pd.metadata->>'team', '')) = lower(COALESCE(efp.team, '')))
     AND (COALESCE(efp.league, '') = '' OR lower(COALESCE(current_pd.metadata->>'league_name', current_pd.metadata->>'league', '')) = lower(COALESCE(efp.league, '')))
   LIMIT 1)
) pd ON TRUE
LEFT JOIN LATERAL (
  WITH by_saved_provider AS MATERIALIZED (
    SELECT image.image_url
    FROM enterprise_player_portraits image
    WHERE image.image_status = 'available'
      AND image.player_id = (CASE WHEN COALESCE(efp.player_id, '') ~ '^[0-9]+([.]0+)?$' THEN (efp.player_id)::numeric::bigint ELSE NULL END)
  ), by_current_provider AS MATERIALIZED (
    SELECT image.image_url
    FROM enterprise_player_portraits image
    WHERE NOT EXISTS (SELECT 1 FROM by_saved_provider)
      AND image.image_status = 'available'
      AND image.player_id = (CASE WHEN COALESCE(pd.metadata->>'player_id', '') ~ '^[0-9]+([.]0+)?$' THEN (pd.metadata->>'player_id')::numeric::bigint ELSE NULL END)
  )
  SELECT * FROM by_saved_provider
  UNION ALL
  SELECT * FROM by_current_provider
  UNION ALL
  (SELECT image.image_url
   FROM enterprise_player_portraits image
   WHERE NOT EXISTS (SELECT 1 FROM by_saved_provider)
     AND NOT EXISTS (SELECT 1 FROM by_current_provider)
     AND image.image_status = 'available'
     AND translate(
        lower(image.player_name),
        'áàâäãåçćčéèêëíìîïñóòôöõúùûüýÿžšđğışöüç',
        'aaaaaaccceeeeiiiinooooouuuuyyzsdgisouc'
      ) = translate(
        lower(COALESCE(efp.name, '')),
        'áàâäãåçćčéèêëíìîïñóòôöõúùûüýÿžšđğışöüç',
        'aaaaaaccceeeeiiiinooooouuuuyyzsdgisouc'
      )
   LIMIT 1)
) epi ON TRUE
"""


def _enterprise_favorite_identity(row: Any) -> Dict[str, Any]:
    data = row._mapping if hasattr(row, "_mapping") else row
    roles_raw = data.get("roles_json") or []
    if isinstance(roles_raw, str):
        try:
            roles_raw = json.loads(roles_raw)
        except json.JSONDecodeError:
            roles_raw = []
    position_counts_raw = data.get("position_counts") or {}
    if isinstance(position_counts_raw, str):
        try:
            position_counts_raw = json.loads(position_counts_raw)
        except json.JSONDecodeError:
            position_counts_raw = {}
    position_counts = position_counts_raw if isinstance(position_counts_raw, dict) else {}

    position_names_raw = data.get("position_names_seen") or []
    if isinstance(position_names_raw, str):
        try:
            position_names_raw = json.loads(position_names_raw)
        except json.JSONDecodeError:
            position_names_raw = []
    position_names_seen = position_names_raw if isinstance(position_names_raw, list) else []

    return {
        "favorite_id": str(data["id"]),
        "player_id": data.get("player_id"),
        "sportmonksPlayerId": _metadata_int(
            {"player_id": data.get("player_id")}, "player_id"
        ),
        "club_player_id": data.get("club_player_id"),
        "name": data.get("name"),
        "nationality": data.get("nationality"),
        "age": data.get("age"),
        "potential": data.get("potential"),
        "form": data.get("form"),
        "gender": data.get("gender"),
        "height": data.get("height"),
        "weight": data.get("weight"),
        "team": data.get("team"),
        "league": data.get("league"),
        "roles": [str(role) for role in roles_raw if str(role).strip()] if isinstance(roles_raw, list) else [],
        "position_counts": position_counts,
        "position_count_total": int(data.get("position_count_total") or sum(int(v) for v in position_counts.values() if isinstance(v, (int, float)))),
        "position_names_seen": [str(role) for role in position_names_seen if str(role).strip()],
        "primary_position_code": data.get("primary_position_code"),
    }


def _get_owned_enterprise_favorite(db: Session, favorite_id: str, user_id: str) -> Any:
    row = db.execute(
        text(
            """
            SELECT efp.id, efp.player_id, efp.club_player_id, efp.name, efp.nationality, efp.age, efp.potential, efp.form,
                   efp.gender, efp.height, efp.weight, efp.team, efp.league, efp.roles_json,
                   epi.image_url AS image_url,
                   pd.metadata->'position_counts' AS position_counts,
                   pd.metadata->>'position_count_total' AS position_count_total,
                   pd.metadata->'position_names_seen' AS position_names_seen,
                   pd.metadata->>'primary_position_code' AS primary_position_code,
                   CASE
                     WHEN lower(pd.metadata->>'is_on_loan') IN ('true', '1', 'yes') THEN TRUE
                     WHEN lower(pd.metadata->>'is_on_loan') IN ('false', '0', 'no') THEN FALSE
                     ELSE NULL
                   END AS is_on_loan,
                   CASE
                     WHEN COALESCE(pd.metadata->>'contract_team_id', '') ~ '^[0-9]+([.]0+)?$'
                     THEN (pd.metadata->>'contract_team_id')::numeric::bigint
                     ELSE NULL
                   END AS contract_team_id,
                   pd.metadata->>'contract_team_name' AS contract_team_name,
                   pd.metadata->>'loan_end_date' AS loan_end_date,
                   pd.metadata->>'contract_end_date' AS contract_end_date,
                   pd.metadata->>'end_date' AS end_date,
                   pd.metadata AS performance_metadata
            FROM enterprise_favorite_players efp
            {favorite_join}
            WHERE efp.id = :favorite_id
              AND efp.user_id = :user_id
            LIMIT 1
            """.format(favorite_join=FAVORITE_PLAYER_DATA_IDENTITY_JOIN)
        ),
        {"favorite_id": favorite_id, "user_id": user_id},
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Favorite not found")
    return row


def _generate_enterprise_report_background(
    report_id: str,
    favorite_id: str,
    user_id: str,
    lang: str,
    version: int,
    player_payload: Dict[str, Any],
) -> None:
    db = SessionLocal()
    try:
        generated = generate_report_content(
            db,
            favorite_id=favorite_id,
            lang=lang,
            version=version,
            player_identity=player_payload,
        )
        db.execute(
            text(
                """
                UPDATE enterprise_scouting_reports
                SET status = 'ready',
                    content = :content,
                    content_json = CAST(:content_json AS jsonb),
                    error = NULL,
                    ready_at = NOW(),
                    updated_at = NOW()
                WHERE id = :id
                  AND user_id = :user_id
                  AND favorite_player_id = :favorite_id
                """
            ),
            {
                "id": report_id,
                "user_id": user_id,
                "favorite_id": favorite_id,
                "content": generated["content"],
                "content_json": json.dumps(generated["content_json"], ensure_ascii=False, default=str),
            },
        )
        db.commit()
    except Exception as exc:
        print(f"[enterprise_report_generation_failed] report_id={report_id} favorite_id={favorite_id} error={exc}")
        db.execute(
            text(
                """
                UPDATE enterprise_scouting_reports
                SET status = 'failed',
                    error = :error,
                    updated_at = NOW()
                WHERE id = :id
                  AND user_id = :user_id
                  AND favorite_player_id = :favorite_id
                """
            ),
            {"id": report_id, "user_id": user_id, "favorite_id": favorite_id, "error": str(exc)},
        )
        db.commit()
    finally:
        db.close()


def _get_player_metadata(db: Session, player_id: str, world_cup_mode: bool) -> Dict[str, Any]:
    table_name = "player_data_wc" if world_cup_mode else "player_data"
    row = db.execute(
        text(f"""
        SELECT metadata
        FROM {table_name}
        WHERE id = :player_id
        LIMIT 1
        """),
        {"player_id": player_id},
    ).mappings().first()
    if not row or not row["metadata"]:
        raise HTTPException(status_code=404, detail="Player not found")
    return dict(row["metadata"])


def _resolve_club_player_row(db: Session, player_id: str, world_cup_mode: bool) -> Any:
    if not world_cup_mode:
        row = db.execute(
            text("""
            SELECT id, metadata
            FROM player_data
            WHERE id = :player_id
            LIMIT 1
            """),
            {"player_id": player_id},
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Club player not found")
        return row

    wc_metadata = _get_player_metadata(db, player_id, True)
    player_name = _metadata_text(wc_metadata, "player_name", "name")
    gender = _metadata_text(wc_metadata, "gender")
    age = _metadata_int(wc_metadata, "age")
    height = _metadata_text(wc_metadata, "height")
    weight = _metadata_text(wc_metadata, "weight")

    row = db.execute(
        text("""
        SELECT id, metadata
        FROM player_data
        WHERE LOWER(TRIM(metadata->>'player_name')) = LOWER(TRIM(:player_name))
          AND (:gender IS NULL OR LOWER(COALESCE(metadata->>'gender', '')) = LOWER(:gender))
          AND (:age IS NULL OR (
                COALESCE(metadata->>'age', '') ~ '^-?[0-9]+([.][0-9]+)?$'
                AND (metadata->>'age')::numeric = :age
              ))
        ORDER BY
          CASE WHEN :height IS NOT NULL AND COALESCE(metadata->>'height', '') = :height THEN 0 ELSE 1 END,
          CASE WHEN :weight IS NOT NULL AND COALESCE(metadata->>'weight', '') = :weight THEN 0 ELSE 1 END,
          id DESC
        LIMIT 1
        """),
        {
            "player_name": player_name,
            "gender": gender,
            "age": age,
            "height": height,
            "weight": weight,
        },
    ).mappings().first()
    if row:
        return row

    nationality = _metadata_text(wc_metadata, "nationality_name", "nationality")
    roles = _metadata_roles(wc_metadata)
    name_tokens = [token for token in re.split(r"\s+", player_name or "") if token]
    last_name = re.sub(r"[^\wÀ-ž'-]", "", name_tokens[-1]) if name_tokens else ""
    last_name = last_name if last_name and last_name.lower() != player_name.lower() else None
    attempts = [
        ("name_gender_age", {"name": player_name, "gender": gender, "minAge": age, "maxAge": age}),
        ("name_nationality_gender", {"name": player_name, "nationality": nationality, "gender": gender}),
        ("name_nationality", {"name": player_name, "nationality": nationality}),
        ("last_name_gender_age", {"name": last_name, "gender": gender, "minAge": age, "maxAge": age}),
        ("last_name_nationality", {"name": last_name, "nationality": nationality}),
        ("name_role", {"name": player_name, "position": roles[0] if roles else None}),
        ("last_name_role", {"name": last_name, "position": roles[0] if roles else None}),
        ("name_only", {"name": player_name}),
        ("last_name_only", {"name": last_name}),
    ]

    for stage, filters in attempts:
        search_filters = {key: value for key, value in filters.items() if value not in (None, "", [])}
        search_filters["limit"] = 10
        search_filters["worldCupMode"] = False
        rows = search_players(db, search_filters)
        print(
            "[enterprise_club_resolve] "
            f"event=fallback stage={stage} wc_player_id={player_id!r} name={player_name!r} "
            f"nationality={nationality!r} gender={gender!r} matches={len(rows)}",
            flush=True,
        )
        if not rows:
            continue

        source_payload = {
            "name": player_name,
            "nationality": nationality,
            "gender": gender,
            "age": age,
        }
        for best in rows:
            club_row = db.execute(
                text("""
                SELECT id, metadata
                FROM player_data
                WHERE id = :player_id
                LIMIT 1
                """),
                {"player_id": best["id"]},
            ).mappings().first()
            if not club_row:
                continue
            if not _is_safe_enterprise_club_candidate(dict(club_row["metadata"] or {}), source_payload, stage):
                print(
                    "[enterprise_club_resolve] "
                    f"event=rejected_candidate stage={stage} wc_player_id={player_id!r} "
                    f"candidate_id={club_row['id']!r} name={player_name!r}",
                    flush=True,
                )
                continue
            print(
                "[enterprise_club_resolve] "
                f"event=resolved stage={stage} wc_player_id={player_id!r} club_player_id={club_row['id']!r} "
                f"name={player_name!r}",
                flush=True,
            )
            return club_row

    raise HTTPException(status_code=404, detail="Matching club player not found")


def _fold_identity_text(value: Any) -> str:
    text_value = str(value or "").strip().lower()
    text_value = unicodedata.normalize("NFKD", text_value)
    text_value = "".join(char for char in text_value if not unicodedata.combining(char))
    text_value = re.sub(r"[^a-z0-9]+", " ", text_value)
    return re.sub(r"\s+", " ", text_value).strip()


def _token_set(value: Any) -> set[str]:
    return {token for token in _fold_identity_text(value).split() if token}


def _is_safe_enterprise_club_candidate(
    candidate_metadata: Dict[str, Any],
    source_payload: Dict[str, Any],
    stage: str,
) -> bool:
    source_name = source_payload.get("name")
    candidate_name = _metadata_text(candidate_metadata, "player_name", "name")
    source_tokens = _token_set(source_name)
    candidate_tokens = _token_set(candidate_name)
    if not source_tokens or not candidate_tokens:
        return False

    source_name_folded = _fold_identity_text(source_name)
    candidate_name_folded = _fold_identity_text(candidate_name)
    full_name_match = source_name_folded == candidate_name_folded
    token_covered = source_tokens.issubset(candidate_tokens) or candidate_tokens.issubset(source_tokens)
    if stage.startswith("last_name") and not full_name_match:
        source_last = next(reversed(source_name_folded.split()), "")
        candidate_last = next(reversed(candidate_name_folded.split()), "")
        if not source_last or source_last != candidate_last:
            return False
        if len(source_tokens) > 1 and len(source_tokens.intersection(candidate_tokens)) < 2:
            return False
    elif not (full_name_match or token_covered):
        return False

    source_team = _fold_identity_text(source_payload.get("team"))
    candidate_team = _fold_identity_text(_metadata_text(candidate_metadata, "team_name", "team", "club"))
    if source_team and candidate_team and source_team != candidate_team:
        return False

    source_nationality = _fold_identity_text(source_payload.get("nationality"))
    candidate_nationality = _fold_identity_text(_metadata_text(candidate_metadata, "nationality_name", "nationality"))
    nationality_aliases = {
        "turkey": {"turkey", "turkiye", "turkiye"},
        "turkiye": {"turkey", "turkiye", "turkiye"},
    }
    if source_nationality and candidate_nationality:
        accepted = nationality_aliases.get(source_nationality, {source_nationality})
        if candidate_nationality not in accepted:
            return False

    source_gender = _fold_identity_text(source_payload.get("gender"))
    candidate_gender = _fold_identity_text(_metadata_text(candidate_metadata, "gender"))
    if source_gender and candidate_gender and source_gender != candidate_gender:
        return False

    source_age = source_payload.get("age")
    candidate_age = _metadata_int(candidate_metadata, "age")
    if source_age is not None and candidate_age is not None:
        try:
            if abs(int(source_age) - int(candidate_age)) > 1:
                return False
        except (TypeError, ValueError):
            pass

    return True


def _resolve_club_player_row_from_favorite_payload(
    db: Session,
    payload: EnterpriseFavoritePlayerIn,
) -> Any | None:
    roles = [role for role in (payload.roles or []) if role]
    attempts = [
        ("name_team_nationality_gender", {"name": payload.name, "team": payload.team, "nationality": payload.nationality, "gender": payload.gender}),
        ("name_team_nationality", {"name": payload.name, "team": payload.team, "nationality": payload.nationality}),
        ("name_team", {"name": payload.name, "team": payload.team}),
        ("name_nationality", {"name": payload.name, "nationality": payload.nationality}),
        ("name_only", {"name": payload.name}),
    ]

    rows = []
    winning_stage = "none"
    for stage, filters in attempts:
        search_filters = {key: value for key, value in filters.items() if value not in (None, "", [])}
        search_filters["limit"] = 10
        search_filters["worldCupMode"] = False
        rows = search_players(db, search_filters)
        print(
            "[enterprise_favorite_save] "
            f"event=snapshot_resolve stage={stage} name={payload.name!r} team={payload.team!r} "
            f"nationality={payload.nationality!r} role={(roles[0] if roles else None)!r} "
            f"matches={len(rows)}",
            flush=True,
        )
        if rows:
            winning_stage = stage
            break

    if not rows:
        return None

    source_payload = {
        "name": payload.name,
        "team": payload.team,
        "nationality": payload.nationality,
        "gender": payload.gender,
        "age": payload.age,
    }
    best = next(
        (
            row
            for row in rows
            if _is_safe_enterprise_club_candidate(row.get("content") or {}, source_payload, winning_stage)
        ),
        None,
    )
    if not best:
        print(
            "[enterprise_favorite_save] "
            f"event=snapshot_resolve_rejected_all stage={winning_stage} name={payload.name!r} "
            f"team={payload.team!r} nationality={payload.nationality!r}",
            flush=True,
        )
        return None

    player_id = str(best["id"])
    print(
        "[enterprise_favorite_save] "
        f"event=snapshot_resolved stage={winning_stage} player_id={player_id} player={payload.name!r}",
        flush=True,
    )
    return _resolve_club_player_row(db, player_id, False)


def _favorite_values_from_club_row(
    club_row: Any,
    potential: int,
    form: int,
) -> Dict[str, Any]:
    metadata = dict(club_row["metadata"] or {})
    return {
        "player_id": _metadata_int(metadata, "player_id"),
        "club_player_id": int(club_row["id"]),
        "name": _metadata_text(metadata, "player_name", "name") or "",
        "nationality": _metadata_text(metadata, "nationality_name", "nationality"),
        "age": _metadata_int(metadata, "age"),
        "potential": potential,
        "form": form,
        "gender": _metadata_text(metadata, "gender"),
        "height": _metadata_text(metadata, "height"),
        "weight": _metadata_text(metadata, "weight"),
        "team": _metadata_text(metadata, "team_name", "team"),
        "league": _metadata_text(metadata, "league_name", "league"),
        "roles": _metadata_roles(metadata),
    }


def _favorite_values_from_payload(payload: EnterpriseFavoritePlayerIn) -> Dict[str, Any]:
    return {
        "player_id": payload.sportmonksPlayerId,
        "club_player_id": None,
        "name": (payload.name or "").strip(),
        "nationality": (payload.nationality or "").strip() or None,
        "age": payload.age,
        "potential": payload.potential if payload.potential is not None else 0,
        "form": payload.form if payload.form is not None else 0,
        "gender": (payload.gender or "").strip() or None,
        "height": str(payload.height).strip() if payload.height is not None else None,
        "weight": str(payload.weight).strip() if payload.weight is not None else None,
        "team": (payload.team or "").strip() or None,
        "league": (payload.league or "").strip() or None,
        "roles": [str(role).strip() for role in (payload.roles or []) if str(role).strip()],
    }


@app.post("/entity-images")
def entity_images(
    payload: ImageLookupBatch,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return {"items": resolve_images(db, payload.items)}


@app.post("/player-pool/search", response_model=list[PlayerPoolSearchRow])
def player_pool_search(
    payload: PlayerPoolSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    if payload.minAge is not None and payload.maxAge is not None and payload.minAge > payload.maxAge:
        raise HTTPException(status_code=400, detail="minAge cannot be greater than maxAge")
    if payload.minHeight is not None and payload.maxHeight is not None and payload.minHeight > payload.maxHeight:
        raise HTTPException(status_code=400, detail="minHeight cannot be greater than maxHeight")
    if payload.minWeight is not None and payload.maxWeight is not None and payload.minWeight > payload.maxWeight:
        raise HTTPException(status_code=400, detail="minWeight cannot be greater than maxWeight")

    return enrich_player_rows(db, search_players(db, payload.model_dump(exclude_none=True)))


@app.post("/player-pool/{player_id}/potential", response_model=PlayerPoolPotentialOut)
def player_pool_reveal_potential(
    player_id: str,
    worldCupMode: bool = FastAPIQuery(False),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    if worldCupMode:
        raise HTTPException(status_code=400, detail="Potential is not available in World Cup mode")
    try:
        return reveal_player_potential(db, player_id, worldCupMode)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Potential reveal failed") from exc


@app.post("/player-pool/{player_id}/form", response_model=PlayerPoolFormOut)
def player_pool_reveal_form(
    player_id: str,
    worldCupMode: bool = FastAPIQuery(False),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        return reveal_player_form(db, player_id, worldCupMode)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Form reveal failed") from exc


@app.post("/player-pool/matchup/comparison", response_model=MatchupComparisonOut)
def player_pool_matchup_comparison(
    payload: MatchupComparisonIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    key = f"{player_usage_key([payload.player1Id, payload.player2Id])}:{uuid.uuid4().hex}"
    with meter_usage(db, user_id, "player_comparison", key):
        return _matchup_comparison(db, payload)


@app.post("/player-pool/matchup/comparisons", response_model=list[MatchupComparisonOut])
def player_pool_matchup_comparisons(
    payload: list[MatchupComparisonIn] = Body(max_length=3),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    player_ids = [player for pair in payload for player in (pair.player1Id, pair.player2Id)]
    key = f"{player_usage_key(player_ids)}:{uuid.uuid4().hex}"
    with meter_usage(db, user_id, "player_comparison", key):
        return [_matchup_comparison(db, pair) for pair in payload]


def _matchup_comparison(db: Session, payload: MatchupComparisonIn):
    try:
        result = get_matchup_comparison(
            db,
            payload.player1Id,
            payload.player2Id,
            bool(payload.worldCupMode),
            payload.player1Sources,
            payload.player2Sources,
            payload.player1SportmonksId,
            payload.player2SportmonksId,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return MatchupComparisonOut.model_validate(result)


@app.get(
    "/player-pool/{player_id}/matchup/sources",
    response_model=list[MatchupComparisonSourceOut],
)
def player_pool_matchup_sources(
    player_id: str,
    sportmonksId: int | None = FastAPIQuery(default=None, gt=0),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        return get_player_comparison_sources(db, player_id, sportmonksId)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/player-pool/options", response_model=PlayerPoolFilterOptionsOut)
def player_pool_options(
    worldCupMode: bool = FastAPIQuery(False),
    includePositions: bool = FastAPIQuery(True),
    teamNationalityOnly: bool = FastAPIQuery(False),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return get_player_pool_filter_options(
        db, worldCupMode, include_positions=includePositions, team_nationality_only=teamNationalityOnly,
    )


@app.post(
    "/player-comp-season/search",
    response_model=list[PlayerCompSeasonCandidateOut],
)
def player_comp_season_search(
    payload: PlayerCompSeasonSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return search_season_players(
        db,
        payload.query,
        payload.limit,
        payload.nationality,
    )


@app.get(
    "/player-comp-season/options",
    response_model=PlayerCompSeasonOptionsOut,
)
def player_comp_season_options(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return {"nationalities": get_season_player_nationalities(db)}


@app.get(
    "/player-comp-season/players/{player_id}/rows",
    response_model=PlayerCompSeasonRowsOut,
)
def player_comp_season_rows(
    player_id: int,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        return get_player_season_rows(db, player_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post(
    "/player-comp-season/aggregate",
    response_model=PlayerCompSeasonAggregateOut,
)
def player_comp_season_aggregate(
    payload: PlayerCompSeasonAggregateIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        return aggregate_player_seasons(
            db,
            payload.playerId,
            [source.model_dump() for source in payload.sources],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/league-pool/options", response_model=LeaguePoolFilterOptionsOut)
def league_pool_options(
    payload: LeaguePoolFilterIn = Body(default=LeaguePoolFilterIn()),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return get_league_pool_options(db, payload.leagues, payload.countries)


@app.post("/league-pool/search", response_model=list[LeaguePoolSearchRow])
def league_pool_search(
    payload: LeaguePoolSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return search_league_pool(db, payload.model_dump())


@app.post("/league-performance/options", response_model=LeaguePerformanceOptionsOut)
def league_performance_options(
    payload: LeaguePoolFilterIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return get_league_performance_options(db, payload.leagues, payload.countries)


@app.post("/league-performance/search", response_model=list[LeaguePerformanceRow])
def league_performance_search(
    payload: LeaguePerformanceSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    return search_league_performance(db, payload.leagues, payload.countries, payload.limit)


@app.post("/league-standings", response_model=LeagueStandingsOut)
def league_standings(
    payload: LeagueStandingsIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        result = get_league_standings(payload.leagueId)
        enqueue_season(db, result)
        return result
    except StandingsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/match-analysis/calendar")
def match_calendar(timezone: str = "Europe/Istanbul", user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from match_analysis_module.daily import calendar_bounds
    try:
        return calendar_bounds(db, timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SportMonksError:
        raise HTTPException(status_code=502, detail="Match calendar is temporarily unavailable") from None


@app.get("/match-analysis/daily")
def daily_matches(day: dt.date = FastAPIQuery(...), timezone: str = "Europe/Istanbul", user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from match_analysis_module.daily import daily_fixtures
    try:
        return daily_fixtures(db, day, timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SportMonksError:
        raise HTTPException(status_code=502, detail="Match data is temporarily unavailable") from None


@app.on_event("startup")
def start_daily_match_cache():
    from match_analysis_module.daily import start_daily_warmer
    start_daily_warmer()


@app.on_event("shutdown")
def stop_daily_match_cache():
    from match_analysis_module.daily import stop_daily_warmer
    stop_daily_warmer()


@app.post("/match-analysis/options", response_model=MatchAnalysisOptionsOut)
def match_analysis_options(
    payload: MatchAnalysisOptionsIn = Body(default=MatchAnalysisOptionsIn()),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    if payload.includeChoices:
        from match_analysis_module.fixture_search import fixture_choices
        return fixture_choices(db)
    return get_match_filter_options(db, payload.country, payload.league)


@app.post("/match-analysis/search", response_model=MatchAnalysisSearchOut)
def match_analysis_search(
    payload: MatchAnalysisSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        filters = payload.model_dump(exclude_none=True)
        if payload.seasonSearch:
            from match_analysis_module.fixture_search import search_season_fixtures
            return search_season_fixtures(db, filters)
        if not filters.get("leagueId"):
            filters["leagueId"] = resolve_league_id(db, payload.league, payload.country)
        filters["homeTeamId"] = resolve_team_id(db, payload.homeTeam)
        filters["awayTeamId"] = resolve_team_id(db, payload.awayTeam)
        return search_fixtures(filters)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SportMonksError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/team-pool/options", response_model=MatchAnalysisOptionsOut)
def team_pool_options(
    payload: MatchAnalysisOptionsIn = Body(default=MatchAnalysisOptionsIn()),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    from match_analysis_module.current_leagues import get_team_filter_options, get_team_selector_options
    if payload.includeChoices:
        return get_team_selector_options(db)
    return get_team_filter_options(db, payload.country, payload.league)


@app.post("/team-pool/search", response_model=list[TeamPoolSearchRow])
def team_pool_search(
    payload: TeamPoolSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    del user_id
    try:
        teams = search_team_pool(db, payload.team, payload.country, payload.league, payload.limit, team_id=payload.teamId)
        return [team_payload(db, team) for team in teams]
    except SportMonksError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/coach-pool/options")
def coach_pool_options(
    coachId: int | None = FastAPIQuery(default=None, gt=0),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return coach_filter_options(db, coachId)


@app.post("/coach-pool/search", response_model=list[CoachPoolRow])
def coach_pool_search(
    payload: CoachPoolSearchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    try:
        return search_coaches(db, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except SportMonksError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.get("/team-pool/{team_id}/matches", response_model=list[TeamPlayedMatchRow])
def team_played_matches(
    team_id: int,
    leagueId: int = FastAPIQuery(...),
    user_id: str = Depends(require_auth),
):
    del user_id
    try:
        return get_team_played_matches(team_id, leagueId)
    except SportMonksError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/team-analysis/report-data", response_model=TeamAnalysisReportOut)
@player_portraits
def team_analysis_report_data(
    payload: TeamAnalysisReportIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
    request: Request = None,
):
    if streaming_requested(request):
        return stream_report(lambda db: team_analysis_report_data(payload, user_id, accept_language, db))
    fixture_ids = list(dict.fromkeys(payload.fixtureIds))
    lang = normalize_lang(accept_language) or "en"
    job = begin_report(db, user_id, payload, lang, TEAM_ANALYSIS_REPORT_VERSION)
    if job['content'] is not None:
        return TeamAnalysisReportOut(**{**job['content'], 'reportId': job['id']})
    def save_partial(content):
        db.execute(text("""UPDATE enterprise_team_reports SET report_content=CAST(:content AS jsonb),updated_at=NOW()
            WHERE id=:id AND user_id=:user_id AND generation_token=CAST(:token AS uuid) AND report_status='processing'"""),
            {'content': json.dumps(content), 'id': job['id'], 'user_id': user_id, 'token': job['token']})
        db.commit()
    configure_progress(persist=save_partial)
    emit_progress(TeamAnalysisReportOut(reportId=job['id'], reports=[]).model_dump())
    try:
        with meter_usage(db, user_id, "team_report", job["id"]) as usage:
            from match_report_module.report import _team_player_metric_reports, load_team_analysis_fixture
            with ThreadPoolExecutor(max_workers=min(5, len(fixture_ids))) as executor:
                reports = list(executor.map(lambda fixture_id: load_team_analysis_fixture(fixture_id, lang), fixture_ids))
            if any(payload.teamId not in {int(team.get('id') or 0) for team in report.get('teams', [])} for report in reports):
                raise HTTPException(422, 'Every selected fixture must include this team')
            emit_progress({"reports": reports}, "statistics")
            narrative = {}
            team_metrics, perspectives = build_team_report_metrics(reports, payload.teamId, lang, narrative=narrative)
            prepared_players = _team_player_metric_reports(reports)
            player_perspectives = build_team_report_player_perspectives(
                reports, payload.teamId, lang, include_ai=False, prepared_player_reports=prepared_players,
            )
            emit_progress({"playerPerspectives": player_perspectives}, "playerPerspectives")
            regional_perspective = build_team_report_regional_perspective(reports, payload.teamId, lang)
            emit_progress({"regionalPerspective": regional_perspective}, "regionalPerspective")
            from match_report_module.team_profile_comparison import enrich_team_profiles
            attack_profile = build_team_report_attack_profile(
                reports, payload.teamId, team_metrics, lang, include_analysis=False, prepared_player_reports=prepared_players,
            )
            defense_profile = build_team_report_defense_profile(
                reports, payload.teamId, team_metrics, lang, include_analysis=False, prepared_player_reports=prepared_players,
            )
            del prepared_players
            strengths, weaknesses = enrich_team_profiles(reports, payload.teamId, lang, attack_profile, defense_profile)
            emit_progress({"attackProfile": attack_profile, "defenseProfile": defense_profile,
                           "strengths": strengths, "weaknesses": weaknesses},
                          ("attackProfile", "defenseProfile", "strengths", "weaknesses"))
            score_flow_profile = build_team_report_score_flow_profile(reports, payload.teamId, lang, include_ai=False)
            emit_progress({"scoreFlowProfile": score_flow_profile}, "scoreFlowProfile")
            overview = build_team_report_overview(
                reports, payload.teamId, perspectives, player_perspectives, {}, regional_perspective,
                attack_profile, defense_profile, score_flow_profile, strengths, weaknesses, lang, narrative=narrative,
            )
            perspectives = narrative.get("perspectives", perspectives)
            emit_progress({"perspectives": perspectives}, "perspectives")
            emit_progress({"overview": overview}, "overview")
            result = TeamAnalysisReportOut(reportId=job['id'], reports=reports, teamMetrics=team_metrics, perspectives=perspectives, playerPerspectives=player_perspectives, regionalPerspective=regional_perspective, attackProfile=attack_profile, defenseProfile=defense_profile, scoreFlowProfile=score_flow_profile, strengths=strengths, weaknesses=weaknesses, overview=overview)
            finish_report(db, user_id, job, result.model_dump(), usage=usage)
            return result
    except Exception as exc:
        import traceback
        frames = [f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}"
                  for frame in traceback.extract_tb(exc.__traceback__)]
        print(f"[enterprise_team_report] event=generation_failed error_type={type(exc).__name__} frames={frames}", flush=True)
        db.rollback()
        finish_report(db, user_id, job)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail="Team report could not be generated. Please try again.") from exc


@app.get("/favorite-matches/count")
def count_enterprise_favorite_matches(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    count = db.execute(text("SELECT count(*) FROM enterprise_favorite_matches WHERE user_id = :user_id"), {"user_id": user_id}).scalar_one()
    return {"count": count}


@app.get("/favorite-matches", response_model=list[EnterpriseFavoriteMatchOut])
def list_enterprise_favorite_matches(
    refresh_fixtures: bool = True,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text(
            """
            SELECT id, fixture_id, fixture_payload, report_type,
                   CASE WHEN report_status = 'ready' AND report_content IS NULL THEN 'not_started'
                        ELSE report_status END AS report_status, created_at
            FROM enterprise_favorite_matches
            WHERE user_id = :user_id
            ORDER BY starting_at DESC, created_at DESC
            """
        ),
        {"user_id": user_id},
    ).mappings().all()
    def current_fixture(fixture_id: int) -> dict[str, Any] | None:
        try:
            return get_fixture(fixture_id)
        except Exception as exc:
            print(
                f"[enterprise_favorite_matches] event=fixture_refresh_failed fixture_id={fixture_id} error={exc}",
                flush=True,
            )
            return None

    fixture_ids = list({int(row["fixture_id"]) for row in rows})
    current_fixtures: dict[int, dict[str, Any]] = {}
    if fixture_ids and refresh_fixtures:
        with ThreadPoolExecutor(max_workers=min(6, len(fixture_ids))) as executor:
            refreshed = executor.map(current_fixture, fixture_ids)
            for fixture_id, fixture in zip(fixture_ids, refreshed):
                if fixture:
                    current_fixtures[fixture_id] = fixture
    return [
        EnterpriseFavoriteMatchOut(
            favoriteId=str(row["id"]),
            fixture=current_fixtures.get(int(row["fixture_id"]), dict(row["fixture_payload"] or {})),
            reportType=str(row.get("report_type") or "post_match"),
            reportStatus=str(row.get("report_status") or ""),
            createdAt=row["created_at"],
        )
        for row in rows
    ]


def _is_completed_enterprise_fixture(fixture: dict[str, Any]) -> bool:
    state = fixture.get("state") or {}
    code = str(
        state.get("code")
        or state.get("short_name")
        or state.get("state")
        or ""
    ).strip().upper().replace(" ", "_")
    if code in {"FT", "AET", "PEN", "WO", "AWARDED"}:
        return True
    name = str(state.get("name") or "").strip().casefold()
    return any(
        marker in name
        for marker in (
            "full time",
            "finished",
            "completed",
            "after extra time",
            "after penalties",
            "walkover",
            "awarded",
        )
    )


def _is_live_enterprise_fixture(fixture: dict[str, Any]) -> bool:
    state = fixture.get("state") or {}
    code = str(state.get("code") or state.get("short_name") or "").strip().upper().replace(" ", "_")
    if code in {"LIVE", "HT", "1ST", "2ND", "ET", "PEN_LIVE", "BREAK", "INT", "SUSP", "INPLAY_1ST_HALF", "INPLAY_2ND_HALF", "INPLAY_ET"}:
        return True
    name = str(state.get("name") or "").strip().casefold()
    return any(marker in name for marker in ("live", "in progress", "half time", "extra time", "penalty shootout"))


def _is_not_started_enterprise_fixture(fixture: dict[str, Any]) -> bool:
    if _is_completed_enterprise_fixture(fixture) or _is_live_enterprise_fixture(fixture):
        return False
    state = fixture.get("state") or {}
    code = str(state.get("code") or state.get("short_name") or "").strip().upper().replace(" ", "_")
    if code in {"NS", "TBA", "POST", "POSTP", "DELAYED"}:
        return True
    name = str(state.get("name") or "").strip().casefold()
    return any(marker in name for marker in ("not started", "scheduled", "to be announced", "postponed", "delayed"))


def _build_pre_match_report(fixture: dict[str, Any], lang: str) -> dict[str, Any]:
    """A compact, viewable pre-match report until richer pre-match sections are added."""
    league = dict(fixture.get("league") or {})
    country = dict(fixture.get("country") or {})
    home = dict(fixture.get("homeTeam") or {})
    away = dict(fixture.get("awayTeam") or {})
    state = dict(fixture.get("state") or {})
    venue = dict(fixture.get("venue") or {})
    season = dict(fixture.get("season") or {})
    stage = dict(fixture.get("stage") or {})
    round_data = dict(fixture.get("round") or {})
    lineup_confirmed = bool(fixture.get("lineupConfirmed"))
    lineup_rows = list(
        fixture.get("officialLineups")
        if lineup_confirmed
        else fixture.get("expectedLineups") or fixture.get("officialLineups") or []
    )
    formations = list(fixture.get("formations") or [])

    def formation_for(team_id: int) -> str:
        row = next(
            (item for item in formations if int(item.get("participant_id") or item.get("team_id") or 0) == team_id),
            {},
        )
        return str(row.get("formation") or row.get("name") or "")

    def team(side: dict[str, Any], location: str) -> dict[str, Any]:
        return {
            "id": int(side.get("id") or 0),
            "name": str(side.get("name") or "—"),
            "image_url": side.get("imageUrl"),
            "coach_id": side.get("coachId"),
            "coach_name": side.get("coachName") or "",
            "coach_image_url": side.get("coachImageUrl"),
            "player_count": int(side.get("playerCount") or 0),
            "location": location,
            "formation": formation_for(int(side.get("id") or 0)) or None,
            "categories": {},
            "extra_metrics": [],
            "expected_metrics": [],
        }

    lineup_count_by_team: dict[int, int] = {}

    def lineup(row: dict[str, Any], index: int) -> dict[str, Any]:
        player = row.get("player") or {}
        position = row.get("position") or {}
        player_id = int(row.get("player_id") or player.get("id") or 0)
        team_id = int(row.get("team_id") or row.get("participant_id") or 0)
        lineup_count_by_team[team_id] = lineup_count_by_team.get(team_id, 0) + 1
        return {
            "player_id": player_id or index + 1,
            "player_name": row.get("player_name") or player.get("display_name") or player.get("name") or "—",
            "player_image_url": player.get("image_path") or row.get("image_path"),
            "team_id": team_id,
            "team_name": "",
            "position_id": row.get("position_id") or position.get("id"),
            "position_name": position.get("name") or row.get("position_name"),
            "starter": bool(row.get("formation_field")) or lineup_count_by_team[team_id] <= 11,
            "jersey_number": row.get("jersey_number"),
            "formation_field": row.get("formation_field"),
            "categories": {},
            "extra_metrics": [],
            "expected_metrics": [],
        }

    content = {
        "report_type": "pre_match",
        "pre_match_schema_version": PRE_MATCH_SCHEMA_VERSION,
        "language": lang,
        "version": MATCH_REPORT_VERSION,
        "fixture": {
            "id": fixture.get("fixtureId"),
            "name": fixture.get("name"),
            "starting_at": fixture.get("startingAt"),
            "leg": fixture.get("leg"),
        },
        "league": {
            "id": league.get("id"),
            "name": league.get("name"),
            "country": {"id": country.get("id"), "name": country.get("name")},
        },
        "season": season,
        "stage": stage,
        "round": round_data,
        "state": {"short_name": state.get("code"), "name": state.get("name")},
        "venue": {
            "id": venue.get("id"),
            "name": venue.get("name"),
            "city_name": venue.get("cityName"),
            "capacity": venue.get("capacity"),
            "surface": venue.get("surface"),
            "image_path": venue.get("imageUrl"),
        },
        "weather": {},
        "teams": [team(home, "home"), team(away, "away")],
        "lineups": [lineup(row, index) for index, row in enumerate(lineup_rows) if isinstance(row, dict)],
        "pre_match_lineup_confirmed": lineup_confirmed,
        "events": [],
        "formations": [],
        "scores": [],
        "periods": [],
        "coaches": [],
        "referees": (
            [{"name": fixture.get("refereeName")}]
            if fixture.get("refereeName")
            else []
        ),
        "pressure": [],
        "trends": [],
        "ball_coordinates": [],
        "summary": [],
        "coverage": {
            "unique_team_metrics": 0,
            "unique_player_metrics": 0,
            "players_with_minutes": 0,
        },
        "temporary_extra_team_metrics": [],
    }
    from match_analysis_module.pre_match_cover import enrich_pre_match_coaches
    content = enrich_pre_match_coaches(content)
    emit_progress(content, "fixture")
    from match_analysis_module.model_profile import enrich_model_profile
    content = enrich_model_profile(content, fixture)
    emit_progress(content, "model_match_profile")
    try:
        content["recent_squad_usage"] = build_recent_squad_usage(fixture, lang)
        if not has_recent_squad_usage(content):
            raise SportMonksError("Historical match sample was not loaded")
    except (SportMonksError, TypeError, ValueError, requests.RequestException) as exc:
        # A provider failure is not a successfully generated empty sample.
        limited = "HTTP 429" in str(exc)
        detail = (
            "Veri sağlayıcısının istek sınırına ulaşıldı. Rapor şu anda yenilenemiyor; lütfen biraz sonra tekrar deneyin."
            if lang == "tr" and limited else
            "Maç geçmişi şu anda alınamıyor. Lütfen biraz sonra tekrar deneyin."
            if lang == "tr" else
            "The data provider's request limit was reached. Please retry refreshing the report shortly."
            if limited else
            "Historical match data is temporarily unavailable. Please try again shortly."
        )
        raise HTTPException(status_code=503, detail=detail) from exc
    emit_progress(content, "recent_squad_usage")
    try:
        standings = get_league_standings(int(league.get("id") or 0))
        standing_by_team: dict[int, dict[str, Any]] = {}
        for table in standings.get("tables") or []:
            for row in table.get("rows") or []:
                team_id = int(row.get("teamId") or 0)
                if team_id and team_id not in standing_by_team:
                    standing_by_team[team_id] = {
                        "position": row.get("position"),
                        "played": row.get("played"),
                        "won": row.get("won"),
                        "drawn": row.get("drawn"),
                        "lost": row.get("lost"),
                        "goal_difference": row.get("goalDifference"),
                        "points": row.get("points"),
                        "table_label": table.get("label") or "",
                    }
        content["league_standings"] = standing_by_team
    except (StandingsError, TypeError, ValueError, requests.RequestException):
        content["league_standings"] = {}
    emit_progress(content, "league_standings")
    return content


@app.post("/pre-match-report-preview", response_model=EnterpriseMatchReportOut)
@player_portraits
def preview_enterprise_pre_match_report(
    payload: EnterpriseFavoriteMatchIn,
    accept_language: str | None = Header(default=None),
    _user_id: str = Depends(require_agreement_for_unmetered_action),
    db: Session = Depends(get_db),
):
    """Generate a development preview without persisting a favorite or report."""
    fixture = payload.fixture
    try:
        current_fixture = get_fixture(
            int(fixture.get("fixtureId") or 0),
            include_team_details=True,
            include_pre_match_data=True,
        )
        if current_fixture:
            fixture = current_fixture
    except (SportMonksError, TypeError, ValueError):
        # The selected fixture payload remains a safe fallback for the preview.
        pass
    if not _is_not_started_enterprise_fixture(fixture):
        raise HTTPException(
            status_code=409,
            detail="A pre-match report preview is only available before the match starts",
        )
    lang = normalize_lang(accept_language) or "en"
    return EnterpriseMatchReportOut(
        favorite_match_id=f"preview-{fixture.get('fixtureId') or 'fixture'}",
        status="ready",
        content_json=_build_pre_match_report(fixture, lang),
        language=lang,
        version=MATCH_REPORT_VERSION,
    )


@app.post("/favorite-matches", response_model=EnterpriseFavoriteMatchOut)
def save_enterprise_favorite_match(
    payload: EnterpriseFavoriteMatchIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    fixture = payload.fixture
    if payload.reportType == "pre_match" and not (_is_not_started_enterprise_fixture(fixture) or _is_live_enterprise_fixture(fixture)):
        raise HTTPException(
            status_code=409,
            detail="A pre-match report can only be saved before the match starts",
        )
    if payload.reportType == "post_match" and not _is_completed_enterprise_fixture(fixture):
        raise HTTPException(
            status_code=409,
            detail="A post-match report can only be saved after the match is completed",
        )
    country = fixture.get("country") or {}
    league = fixture.get("league") or {}
    home_team = fixture.get("homeTeam") or {}
    away_team = fixture.get("awayTeam") or {}
    required = {
        "fixtureId": fixture.get("fixtureId"),
        "startingAt": fixture.get("startingAt"),
        "homeTeam.id": home_team.get("id"),
        "homeTeam.name": home_team.get("name"),
        "awayTeam.id": away_team.get("id"),
        "awayTeam.name": away_team.get("name"),
    }
    missing = [key for key, value in required.items() if value is None or value == ""]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing fixture fields: {', '.join(missing)}")

    values = {
        "user_id": user_id,
        "fixture_id": int(fixture["fixtureId"]),
        "report_type": payload.reportType,
        "starting_at": fixture["startingAt"],
        "country_id": country.get("id"),
        "country_name": str(country.get("name") or ""),
        "country_image_url": country.get("imageUrl"),
        "league_id": league.get("id"),
        "league_name": str(league.get("name") or ""),
        "league_image_url": league.get("imageUrl"),
        "home_team_id": int(home_team["id"]),
        "home_team_name": str(home_team["name"]),
        "home_team_image_url": home_team.get("imageUrl"),
        "home_score": home_team.get("score"),
        "away_team_id": int(away_team["id"]),
        "away_team_name": str(away_team["name"]),
        "away_team_image_url": away_team.get("imageUrl"),
        "away_score": away_team.get("score"),
        "state_code": (fixture.get("state") or {}).get("code"),
        "state_name": (fixture.get("state") or {}).get("name"),
        "result_info": fixture.get("resultInfo"),
        "fixture_payload": json.dumps(fixture),
    }
    row = db.execute(
        text(
            """
            INSERT INTO enterprise_favorite_matches (
              user_id, fixture_id, report_type, starting_at,
              country_id, country_name, country_image_url,
              league_id, league_name, league_image_url,
              home_team_id, home_team_name, home_team_image_url, home_score,
              away_team_id, away_team_name, away_team_image_url, away_score,
              state_code, state_name, result_info, fixture_payload
            ) VALUES (
              :user_id, :fixture_id, :report_type, :starting_at,
              :country_id, :country_name, :country_image_url,
              :league_id, :league_name, :league_image_url,
              :home_team_id, :home_team_name, :home_team_image_url, :home_score,
              :away_team_id, :away_team_name, :away_team_image_url, :away_score,
              :state_code, :state_name, :result_info, CAST(:fixture_payload AS jsonb)
            )
            ON CONFLICT (user_id, fixture_id, report_type) DO UPDATE SET
              starting_at = EXCLUDED.starting_at,
              country_id = EXCLUDED.country_id,
              country_name = EXCLUDED.country_name,
              country_image_url = EXCLUDED.country_image_url,
              league_id = EXCLUDED.league_id,
              league_name = EXCLUDED.league_name,
              league_image_url = EXCLUDED.league_image_url,
              home_team_id = EXCLUDED.home_team_id,
              home_team_name = EXCLUDED.home_team_name,
              home_team_image_url = EXCLUDED.home_team_image_url,
              home_score = EXCLUDED.home_score,
              away_team_id = EXCLUDED.away_team_id,
              away_team_name = EXCLUDED.away_team_name,
              away_team_image_url = EXCLUDED.away_team_image_url,
              away_score = EXCLUDED.away_score,
              state_code = EXCLUDED.state_code,
              state_name = EXCLUDED.state_name,
              result_info = EXCLUDED.result_info,
              fixture_payload = EXCLUDED.fixture_payload,
              updated_at = now()
            RETURNING id, fixture_payload, report_type, report_status, created_at
            """
        ),
        values,
    ).mappings().one()
    db.commit()
    return EnterpriseFavoriteMatchOut(
        favoriteId=str(row["id"]),
        fixture=dict(row["fixture_payload"] or {}),
        reportType=str(row.get("report_type") or "post_match"),
        reportStatus=str(row.get("report_status") or "not_started"),
        createdAt=row["created_at"],
    )


@app.delete("/favorite-matches/fixture/{fixture_id}", status_code=204)
def delete_enterprise_favorite_match(
    fixture_id: int,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    if fixture_id <= 0:
        raise HTTPException(status_code=422, detail="Invalid fixture ID")
    # The portfolio displays one row per fixture, including both report types.
    deleted = db.execute(
        text("DELETE FROM enterprise_favorite_matches WHERE fixture_id=:fixture_id AND user_id=:user_id"),
        {"fixture_id": fixture_id, "user_id": user_id},
    ).rowcount
    if not deleted:
        raise HTTPException(status_code=404, detail="Favorite match not found")
    db.commit()


@app.post("/favorite-matches/{favorite_id}/player-comparison")
@player_portraits
def enterprise_pre_match_player_comparison(favorite_id: uuid.UUID, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from match_analysis_module.pre_match_player_comparison import prepare_saved_comparison
    row = db.execute(text("""SELECT report_content,fixture_payload FROM enterprise_favorite_matches
        WHERE id=:id AND user_id=:uid AND report_type='pre_match' AND report_status='ready'"""),
        {'id':str(favorite_id),'uid':user_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail='Saved pre-match report not found')
    content = dict(row['report_content'] or {})
    usage = content.get('recent_squad_usage') or {}
    fixture = dict(row['fixture_payload'] or {})
    original_teams = json.dumps(usage.get('teams') or [],default=str)
    db.rollback()  # Do not hold a database connection while filling older snapshots.
    try:
        result = prepare_saved_comparison((str(favorite_id),original_teams),usage,fixture)
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(status_code=409, detail='The saved comparison window is incomplete; regenerate the report') from exc
    except (SportMonksError,requests.RequestException,RuntimeError,TimeoutError) as exc:
        raise HTTPException(status_code=503, detail='Selected match statistics are temporarily unavailable; try again') from exc
    changed = db.execute(text("""UPDATE enterprise_favorite_matches SET report_content=jsonb_set(
        report_content,'{recent_squad_usage,player_comparison}',CAST(:data AS jsonb),true)
        WHERE id=:id AND user_id=:uid AND report_type='pre_match' AND report_status='ready'
          AND report_content->'recent_squad_usage'->'teams'=CAST(:original AS jsonb)"""),
        {'id':str(favorite_id),'uid':user_id,'data':json.dumps(result,default=str),'original':original_teams}).rowcount
    db.commit()
    if not changed:
        raise HTTPException(status_code=409, detail='The report changed; reopen it to compare players')
    return result


@app.get("/favorite-matches/{favorite_id}/player-match-percentiles")
def enterprise_post_match_player_percentiles(favorite_id: uuid.UUID, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from match_report_module.player_percentiles import match_player_percentiles
    row = db.execute(text("""SELECT report_content,fixture_payload FROM enterprise_favorite_matches
        WHERE id=:id AND user_id=:uid AND report_type='post_match' AND report_status='ready' AND report_content IS NOT NULL"""),
        {'id': str(favorite_id), 'uid': user_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail='Saved post-match report not found')
    return match_player_percentiles(db, row['report_content'], row['fixture_payload'] or {})


def upgrade_saved_pre_match_score_flow(db, report_id, user_id, content):
    if not content.get('recent_squad_usage'):
        return content
    from match_analysis_module.saved_score_flow import upgrade_pre_match
    from match_analysis_module.saved_player_highlights import upgrade_player_highlights
    from match_analysis_module.pre_match_cover import enrich_pre_match_coaches
    db.rollback()  # Release the read connection before team lookups or narrative generation.
    upgraded = upgrade_player_highlights(enrich_pre_match_coaches(upgrade_pre_match(content)))
    if upgraded is not content:
        usage = upgraded['recent_squad_usage']
        db.execute(text("""UPDATE enterprise_favorite_matches SET report_content=jsonb_set(jsonb_set(jsonb_set(
            jsonb_set(report_content,'{recent_squad_usage,teams}',CAST(:teams AS jsonb),true),
            '{recent_squad_usage,score_flow_perspectives}',CAST(:perspectives AS jsonb),true),
            '{recent_squad_usage,player_perspectives}',CAST(:player_perspectives AS jsonb),true),
            '{teams}',CAST(:report_teams AS jsonb),true)
            WHERE id=:id AND user_id=:uid"""),
            {'teams': json.dumps(usage['teams']), 'perspectives': json.dumps(usage.get('score_flow_perspectives') or {}),
             'player_perspectives':json.dumps(usage.get('player_perspectives') or {}),
             'report_teams':json.dumps(upgraded['teams']),
             'id': str(report_id), 'uid': user_id})
        db.commit()
    return upgraded


def upgrade_saved_pre_match_findings(db, report_id, user_id, content, snapshot_teams=None):
    from match_analysis_module.pre_match_findings import (
        FINDINGS_VERSION, enrich_pre_match_findings, enrich_tactical_plans, findings_complete, tactical_plan_key,
    )

    from match_analysis_module.pre_match_competition_findings import VERSION as SCOPED_FINDINGS_VERSION, build_scoped_findings

    usage = content.get("recent_squad_usage") or {}
    lang = content.get("language") or "en"
    scoped_current = usage.get("scoped_team_findings_version") == SCOPED_FINDINGS_VERSION
    current = (usage.get("team_findings_version") == FINDINGS_VERSION
               and (scoped_current or findings_complete(usage.get("team_findings") or {}))
               and usage.get("team_tactical_plans_key") == tactical_plan_key(usage, lang))
    if not usage or (current and scoped_current):
        return content
    db.rollback()
    has_scopes = all(str(team["team_id"]) in (usage.get("scoped_team_findings") or {}) for team in usage.get("teams") or [])
    upgraded = content if current or scoped_current or has_scopes else enrich_pre_match_findings(content)
    findings = (upgraded["recent_squad_usage"] if current else
                enrich_tactical_plans(upgraded["recent_squad_usage"], content.get("teams") or [], lang))
    if not scoped_current:
        rebuilt = build_scoped_findings(findings.get("teams") or [], lang, content)
        scoped = {**(findings.get("scoped_team_findings") or {}), **rebuilt}
        if scoped:
            findings = {**findings, "scoped_team_findings": scoped,
                        "scoped_team_findings_version": SCOPED_FINDINGS_VERSION if len(rebuilt) == len(findings["teams"]) else 0}
    if findings != usage:
        patch = {key: findings[key] for key in (
            "team_findings", "team_findings_version", "team_tactical_plans", "team_tactical_plans_key",
            "scoped_team_findings", "scoped_team_findings_version",
        ) if key in findings}
        db.execute(text("""UPDATE enterprise_favorite_matches
            SET report_content=jsonb_set(report_content, '{recent_squad_usage}',
                (report_content->'recent_squad_usage') || CAST(:patch AS jsonb), false)
            WHERE id=:id AND user_id=:uid AND report_status='ready' AND report_type='pre_match'
              AND report_content->'recent_squad_usage'->'teams'=CAST(:teams AS jsonb)
              AND (report_content#>'{recent_squad_usage,team_findings}') IS NOT DISTINCT FROM CAST(:previous AS jsonb)"""),
            {'id': str(report_id), 'uid': user_id, 'teams': json.dumps(snapshot_teams if snapshot_teams is not None else usage['teams']),
             'patch': json.dumps(patch),
             'previous': json.dumps(usage['team_findings']) if 'team_findings' in usage else None})
        db.commit()
    return {**upgraded, "recent_squad_usage": findings}


@app.get("/favorite-matches/{favorite_id}/report", response_model=EnterpriseMatchReportOut)
@player_portraits
def open_enterprise_match_report(
    favorite_id: uuid.UUID,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = db.execute(text("""SELECT id, report_content, report_type, fixture_payload FROM enterprise_favorite_matches
        WHERE id=:id AND user_id=:user_id AND report_status='ready' AND report_content IS NOT NULL"""),
        {"id": str(favorite_id), "user_id": user_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Saved match report not found")
    content = dict(row['report_content'])
    fixture = dict(row['fixture_payload'] or {})
    requires_regeneration = (row['report_type'] == 'pre_match'
        and _is_not_started_enterprise_fixture(fixture)
        and (content.get('pre_match_schema_version') != PRE_MATCH_SCHEMA_VERSION
             or content.get('version') != MATCH_REPORT_VERSION
             or not has_recent_squad_usage(content)))
    if requires_regeneration:
        record_ready_report_open(db, user_id, row['report_type'], row['id'])
        return EnterpriseMatchReportOut(
            favorite_match_id=str(row['id']), status="ready", requires_regeneration=True,
            content_json=with_coach_portraits(db, sanitize_player_highlights(sanitize_percentages(normalize_crossing_metrics(content)))),
            language=content.get('language') or 'en', version=int(content.get('version') or 1),
        )
    if row['report_type'] == 'pre_match':
        content = upgrade_saved_pre_match_score_flow(db, row['id'], user_id, content)
    else:
        from match_report_module.saved_profiles import upgrade_saved_match_profiles
        content = upgrade_saved_match_profiles(db,row['id'],user_id,content)
    from match_analysis_module.model_profile import enrich_model_profile
    content = enrich_model_profile(content, fixture)
    from standings_module.comparison_ranks import enrich_report_comparison_ranks
    snapshot_teams = (content.get("recent_squad_usage") or {}).get("teams")
    content = enrich_report_comparison_ranks(content, fixture, report_key=str(row['id']))
    if row['report_type'] == "pre_match":
        content = upgrade_saved_pre_match_findings(db, row["id"], user_id, content, snapshot_teams)
    record_ready_report_open(db,user_id,row["report_type"] or "post_match",row["id"])
    return EnterpriseMatchReportOut(
        favorite_match_id=str(row['id']), status="ready",
        content_json=with_coach_portraits(db, sanitize_player_highlights(sanitize_percentages(normalize_crossing_metrics(content)))),
        language=content.get('language') or 'en', version=int(content.get('version') or 1),
    )


@app.post("/favorite-matches/{favorite_id}/report", response_model=EnterpriseMatchReportOut)
@player_portraits
def create_enterprise_match_report(
    favorite_id: str,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
    request: Request = None,
):
    if streaming_requested(request):
        return stream_report(lambda db: create_enterprise_match_report(favorite_id, user_id, accept_language, db))
    from report_module.generation_lease import match_report_lease
    with match_report_lease(favorite_id, user_id) as owner:
        if not owner:
            pending = db.execute(text("SELECT id,report_content FROM enterprise_favorite_matches WHERE id=:id AND user_id=:uid"),
                {'id':favorite_id,'uid':user_id}).mappings().first()
            if not pending:
                raise HTTPException(404, "Favorite match not found")
            return EnterpriseMatchReportOut(favorite_match_id=str(pending['id']), status='processing',
                content_json=pending['report_content'], language=normalize_lang(accept_language) or 'en', version=MATCH_REPORT_VERSION)
        lang = normalize_lang(accept_language) or "en"
        row = db.execute(
            text(
                """
                SELECT id, fixture_id, fixture_payload, report_type, state_code, state_name,
                       report_status, report_content,
                       (report_status='processing' AND updated_at<NOW()-INTERVAL '30 minutes') AS stale
                FROM enterprise_favorite_matches
                WHERE id = :favorite_id AND user_id = :user_id
                LIMIT 1
                """
            ),
            {"favorite_id": favorite_id, "user_id": user_id},
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Favorite match not found")
        report_type = str(row.get("report_type") or "post_match")
        cached = dict(row["report_content"] or {})
        if (
            row["report_status"] == "ready"
            and (report_type != "pre_match" or has_recent_squad_usage(cached))
            and (cached.get("version") == MATCH_REPORT_VERSION
                 or (report_type == "pre_match" and not _is_not_started_enterprise_fixture(dict(row.get("fixture_payload") or {}))))
            and cached.get("language") == lang
            and (
                report_type != "pre_match"
                or cached.get("pre_match_schema_version") == PRE_MATCH_SCHEMA_VERSION
                or not _is_not_started_enterprise_fixture(dict(row.get("fixture_payload") or {}))
            )
        ):
            if report_type == "pre_match":
                cached = upgrade_saved_pre_match_score_flow(db, row["id"], user_id, cached)
            else:
                from match_report_module.saved_profiles import upgrade_saved_match_profiles
                cached = upgrade_saved_match_profiles(db,row["id"],user_id,cached)
            from match_analysis_module.model_profile import enrich_model_profile
            cached = enrich_model_profile(cached, dict(row.get("fixture_payload") or {}))
            from standings_module.comparison_ranks import enrich_report_comparison_ranks
            snapshot_teams = (cached.get("recent_squad_usage") or {}).get("teams")
            cached = enrich_report_comparison_ranks(cached, dict(row.get("fixture_payload") or {}))
            if report_type == "pre_match":
                cached = upgrade_saved_pre_match_findings(db, row["id"], user_id, cached, snapshot_teams)
            return EnterpriseMatchReportOut(
                favorite_match_id=str(row["id"]),
                status="ready",
                content_json=with_coach_portraits(db, sanitize_player_highlights(sanitize_percentages(normalize_crossing_metrics(cached)))),
                language=lang,
                version=MATCH_REPORT_VERSION,
            )
        fixture = dict(row.get("fixture_payload") or {})
        if report_type == "pre_match" and not _is_not_started_enterprise_fixture(fixture):
            raise HTTPException(
                status_code=409,
                detail="A pre-match report can only be created before the match starts",
            )
        if report_type == "post_match" and not _is_completed_enterprise_fixture(
            {"state": {"code": row["state_code"], "name": row["state_name"]}}
        ):
            raise HTTPException(
                status_code=409,
                detail="A post-match report can only be created after the match is completed",
            )
        # Owning the database lease proves no current worker owns this report.
        # A processing row left by an interrupted process can resume immediately.

        action_key = f"{row['fixture_id']}:{lang}"
        with meter_usage(db, user_id, report_type + "_report", action_key) as usage:
            db.execute(
                text(
                    """
                    UPDATE enterprise_favorite_matches
                    SET report_status = 'processing', report_error = NULL, updated_at = NOW()
                    WHERE id = :favorite_id AND user_id = :user_id
                    """
                ),
                {"favorite_id": favorite_id, "user_id": user_id},
            )
            db.commit()
            preserve_saved_report = bool(cached) and (
                row["report_status"] == "ready"
                or (report_type == "pre_match" and has_recent_squad_usage(cached))
            )
            def save_partial(content):
                # Stream refresh progress without overwriting the last saved report.
                if preserve_saved_report:
                    return
                db.execute(text("""UPDATE enterprise_favorite_matches SET report_content=CAST(:content AS jsonb),updated_at=NOW()
                    WHERE id=:id AND user_id=:user_id AND report_status='processing'"""),
                    {'content': json.dumps(content), 'id': favorite_id, 'user_id': user_id})
                db.commit()
            configure_progress(lambda content: {
                'favorite_match_id': favorite_id, 'status': 'processing', 'content_json': content,
                'language': lang, 'version': MATCH_REPORT_VERSION,
            }, save_partial)
            try:
                content = (
                    _build_pre_match_report(fixture, lang)
                    if report_type == "pre_match"
                    else generate_match_report(int(row["fixture_id"]), lang)
                )
                db.execute(
                    text(
                        """
                        UPDATE enterprise_favorite_matches
                        SET report_status = 'ready',
                            report_content = CAST(:content AS jsonb),
                            report_error = NULL,
                            report_ready_at = NOW(),
                            updated_at = NOW()
                        WHERE id = :favorite_id AND user_id = :user_id
                        """
                    ),
                    {
                        "favorite_id": favorite_id,
                        "user_id": user_id,
                        "content": json.dumps(content, ensure_ascii=False, default=str),
                    },
                )
                commit_usage_work(db, usage)
                return EnterpriseMatchReportOut(
                    favorite_match_id=str(row["id"]),
                    status="ready",
                    content_json=with_coach_portraits(db, content),
                    language=lang,
                    version=MATCH_REPORT_VERSION,
                )
            except Exception as exc:
                db.rollback()
                db.execute(
                    text(
                        """
                        UPDATE enterprise_favorite_matches
                        SET report_status = :status, report_error = :error, updated_at = NOW()
                        WHERE id = :favorite_id AND user_id = :user_id
                        """
                    ),
                    {"favorite_id": favorite_id, "user_id": user_id, "error": str(exc),
                     "status": "ready" if preserve_saved_report else "failed"},
                )
                db.commit()
                print(
                    f"[enterprise_match_report] event=failed favorite_id={favorite_id} fixture_id={row['fixture_id']} error={exc}",
                    flush=True,
                )
                if isinstance(exc, HTTPException):
                    raise
                raise HTTPException(status_code=502, detail="Match report generation failed") from exc


@app.get("/tactic-boards/team-search")
def search_enterprise_tactic_teams(
    query: str = FastAPIQuery(min_length=2, max_length=200),
    limit: int = FastAPIQuery(default=12, ge=1, le=50),
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return search_tactic_teams(db, query, limit)


@app.get("/tactic-boards", response_model=list[EnterpriseTacticBoardOut])
def list_enterprise_tactic_boards(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return list_tactic_boards(db, user_id)


@app.post("/tactic-boards", response_model=EnterpriseTacticBoardOut)
def create_enterprise_tactic_board(
    payload: EnterpriseTacticBoardIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
    draft_id: uuid.UUID | None = FastAPIQuery(default=None),
):
    board_id = str(draft_id or uuid.uuid4())
    if existing := get_tactic_board(db, user_id, board_id):
        return existing
    with meter_usage(db, user_id, "tactic_board", board_id) as usage:
        existing = get_tactic_board(db, user_id, board_id)
        if existing:
            usage.consume = False
            return existing
        return create_tactic_board(db, user_id, payload, board_id=board_id, usage=usage)


@app.post("/tactic-boards/export", status_code=204)
def authorize_tactic_board_export(
    draft_id: uuid.UUID,
    saved: bool = False,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    board_id = str(draft_id)
    if saved:
        if not get_tactic_board(db, user_id, board_id):
            raise HTTPException(404, "Tactic board not found")
        return Response(status_code=204)
    with meter_usage(db, user_id, "tactic_board", board_id):
        return Response(status_code=204)


@app.patch("/tactic-boards/{board_id}", response_model=EnterpriseTacticBoardOut)
def update_enterprise_tactic_board(
    board_id: str,
    payload: EnterpriseTacticBoardIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return update_tactic_board(db, user_id, board_id, payload)


@app.delete("/tactic-boards/{board_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_enterprise_tactic_board(
    board_id: str,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return delete_tactic_board(db, user_id, board_id)


@app.get("/favorite-players", response_model=list[EnterpriseFavoritePlayerOut])
def list_enterprise_favorite_players(
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
        SELECT efp.id, efp.player_id, efp.club_player_id, efp.name, efp.nationality, efp.age, efp.potential, efp.form,
               efp.gender, efp.height, efp.weight, efp.team, efp.league, efp.roles_json, efp.created_at,
               epi.image_url AS image_url,
               pd.metadata->'position_counts' AS position_counts,
               pd.metadata->>'position_count_total' AS position_count_total,
               pd.metadata->'position_names_seen' AS position_names_seen,
               pd.metadata->>'primary_position_code' AS primary_position_code,
               CASE
                 WHEN lower(pd.metadata->>'is_on_loan') IN ('true', '1', 'yes') THEN TRUE
                 WHEN lower(pd.metadata->>'is_on_loan') IN ('false', '0', 'no') THEN FALSE
                 ELSE NULL
               END AS is_on_loan,
               CASE
                 WHEN COALESCE(pd.metadata->>'contract_team_id', '') ~ '^[0-9]+([.]0+)?$'
                 THEN (pd.metadata->>'contract_team_id')::numeric::bigint
                 ELSE NULL
               END AS contract_team_id,
               pd.metadata->>'contract_team_name' AS contract_team_name,
               pd.metadata->>'loan_end_date' AS loan_end_date,
               pd.metadata->>'contract_end_date' AS contract_end_date,
                   pd.metadata->>'end_date' AS end_date,
                   pd.metadata AS performance_metadata
        FROM enterprise_favorite_players efp
        {favorite_join}
        WHERE efp.user_id = :user_id
        ORDER BY efp.created_at DESC
        """.format(favorite_join=FAVORITE_PLAYER_DATA_IDENTITY_JOIN)),
        {"user_id": user_id},
    ).mappings().all()
    league_names = list({row["league"] for row in rows if row.get("league")})
    countries_by_league = {}
    countries_by_team = {}
    if league_names:
        contexts = db.execute(text("""
            SELECT DISTINCT league_name, team_name, league_country_name
            FROM player_comp_data
            WHERE league_name = ANY(CAST(:leagues AS text[]))
              AND NULLIF(TRIM(league_country_name), '') IS NOT NULL
        """), {"leagues": league_names}).mappings().all()
        for context in contexts:
            league = context["league_name"]
            country = context["league_country_name"]
            countries_by_league.setdefault(league, set()).add(country)
            countries_by_team.setdefault((league, context["team_name"]), set()).add(country)
    result = []
    for row in rows:
        data = dict(row)
        countries = countries_by_team.get((row.get("league"), row.get("team"))) or countries_by_league.get(row.get("league"), set())
        data["league_country_name"] = next(iter(countries)) if len(countries) == 1 else None
        result.append(_favorite_out(data))
    return result


@app.post("/favorite-players", response_model=EnterpriseFavoritePlayerOut)
def save_enterprise_favorite_player(
    payload: EnterpriseFavoritePlayerIn,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    print(
        "[enterprise_favorite_save] "
        f"event=request has_player_id={bool(payload.playerId)} "
        f"player_id={payload.playerId!r} sportmonks_player_id={payload.sportmonksPlayerId!r} "
        f"name={payload.name!r} team={payload.team!r}",
        flush=True,
    )
    club_row = None
    if payload.sportmonksPlayerId is not None:
        club_row = db.execute(
            text("""
            SELECT id, metadata
            FROM player_data
            WHERE COALESCE(metadata->>'player_id', '') ~ '^[0-9]+([.]0+)?$'
              AND (metadata->>'player_id')::numeric::bigint = :player_id
            LIMIT 1
            """),
            {"player_id": payload.sportmonksPlayerId},
        ).mappings().first()
    if club_row is not None:
        payload.playerId = str(club_row["id"])
    elif payload.playerId and (payload.sportmonksPlayerId is None or bool(payload.worldCupMode)):
        club_row = _resolve_club_player_row(db, payload.playerId, bool(payload.worldCupMode))
    else:
        club_row = _resolve_club_player_row_from_favorite_payload(db, payload)
        if club_row is None:
            print(
                "[enterprise_favorite_save] "
                f"event=snapshot_resolve_failed name={payload.name!r} team={payload.team!r}",
                flush=True,
            )
            favorite_values = _favorite_values_from_payload(payload)
        else:
            payload.playerId = str(club_row["id"])

    if payload.playerId:
        club_player_id = int(club_row["id"])
        potential = reveal_player_potential(db, club_player_id, False)["potential"]
        form = reveal_player_form(db, club_player_id, False)["form"]
        favorite_values = _favorite_values_from_club_row(club_row, potential, form)

    if not favorite_values["name"]:
        raise HTTPException(status_code=400, detail="Player name is missing")

    existing = db.execute(
        text("""
        SELECT id
        FROM enterprise_favorite_players
        WHERE user_id = :user_id
          AND (
            (:player_id IS NOT NULL AND player_id = :player_id)
            OR (
              lower(name) = lower(:name)
              AND lower(COALESCE(nationality, '')) = lower(COALESCE(:nationality, ''))
            )
          )
        ORDER BY CASE WHEN :player_id IS NOT NULL AND player_id = :player_id THEN 0 ELSE 1 END
        LIMIT 1
        """),
        {
            "user_id": user_id,
            "player_id": str(favorite_values["player_id"]) if favorite_values["player_id"] is not None else None,
            "name": favorite_values["name"],
            "nationality": favorite_values["nationality"],
        },
    ).mappings().first()

    favorite_id = str(existing["id"]) if existing else str(uuid.uuid4())
    params = {
        "id": favorite_id,
        "user_id": user_id,
        "player_id": str(favorite_values["player_id"]) if favorite_values["player_id"] is not None else None,
        "player_name": favorite_values["name"],
        "club_player_id": favorite_values["club_player_id"],
        "name": favorite_values["name"],
        "nationality": favorite_values["nationality"],
        "age": favorite_values["age"],
        "potential": favorite_values["potential"],
        "form": favorite_values["form"],
        "gender": favorite_values["gender"],
        "height": favorite_values["height"],
        "weight": favorite_values["weight"],
        "team": favorite_values["team"],
        "league": favorite_values["league"],
        "roles_json": json.dumps(favorite_values["roles"], ensure_ascii=False),
    }
    print(
        "[enterprise_favorite_save] "
        f"event=upsert favorite_id={favorite_id} club_player_id={favorite_values['club_player_id']!r} "
        f"name={favorite_values['name']!r}",
        flush=True,
    )

    if existing:
        db.execute(
            text("""
            UPDATE enterprise_favorite_players
            SET player_id = :player_id,
                player_name = :player_name,
                club_player_id = :club_player_id,
                name = :name,
                nationality = :nationality,
                age = :age,
                potential = :potential,
                form = :form,
                gender = :gender,
                height = :height,
                weight = :weight,
                team = :team,
                league = :league,
                roles_json = CAST(:roles_json AS jsonb)
            WHERE id = :id
              AND user_id = :user_id
            """),
            params,
        )
    else:
        db.execute(
            text("""
            INSERT INTO enterprise_favorite_players (
                id, user_id, player_id, player_name, club_player_id, name, nationality, age,
                potential, form, gender, height, weight, team, league,
                roles_json
            )
            VALUES (
                :id, :user_id, :player_id, :player_name, :club_player_id, :name, :nationality, :age,
                :potential, :form, :gender, :height, :weight, :team, :league,
                CAST(:roles_json AS jsonb)
            )
            """),
            params,
        )

    db.commit()
    row = db.execute(
        text("""
        SELECT efp.id, efp.player_id, efp.club_player_id, efp.name, efp.nationality, efp.age, efp.potential, efp.form,
               efp.gender, efp.height, efp.weight, efp.team, efp.league, efp.roles_json,
               epi.image_url AS image_url,
               pd.metadata->'position_counts' AS position_counts,
               pd.metadata->>'position_count_total' AS position_count_total,
               pd.metadata->'position_names_seen' AS position_names_seen,
               pd.metadata->>'primary_position_code' AS primary_position_code,
               CASE
                 WHEN lower(pd.metadata->>'is_on_loan') IN ('true', '1', 'yes') THEN TRUE
                 WHEN lower(pd.metadata->>'is_on_loan') IN ('false', '0', 'no') THEN FALSE
                 ELSE NULL
               END AS is_on_loan,
               CASE
                 WHEN COALESCE(pd.metadata->>'contract_team_id', '') ~ '^[0-9]+([.]0+)?$'
                 THEN (pd.metadata->>'contract_team_id')::numeric::bigint
                 ELSE NULL
               END AS contract_team_id,
               pd.metadata->>'contract_team_name' AS contract_team_name,
               pd.metadata->>'loan_end_date' AS loan_end_date,
               pd.metadata->>'contract_end_date' AS contract_end_date,
                   pd.metadata->>'end_date' AS end_date,
                   pd.metadata AS performance_metadata
        FROM enterprise_favorite_players efp
        {favorite_join}
        WHERE efp.id = :id
          AND efp.user_id = :user_id
        """.format(favorite_join=FAVORITE_PLAYER_DATA_IDENTITY_JOIN)),
        {"id": favorite_id, "user_id": user_id},
    ).mappings().first()
    return _favorite_out(row)



def _resolve_enterprise_player_pool_report_club_row(db: Session, player_payload: Dict[str, Any]) -> Any | None:
    sportmonks_player_id = _metadata_int(
        {
            "player_id": (
                player_payload.get("sportmonksPlayerId")
                or player_payload.get("sportmonks_player_id")
                or player_payload.get("player_id")
            )
        },
        "player_id",
    )
    if sportmonks_player_id is not None:
        row = db.execute(
            text("""
            SELECT id, metadata
            FROM player_data
            WHERE COALESCE(metadata->>'player_id', '') ~ '^[0-9]+([.]0+)?$'
              AND (metadata->>'player_id')::numeric::bigint = :player_id
            LIMIT 1
            """),
            {"player_id": sportmonks_player_id},
        ).mappings().first()
        if row:
            return row
        print(
            "[enterprise_player_pool_report] "
            f"event=sportmonks_id_not_found sportmonks_player_id={sportmonks_player_id!r} "
            f"name={player_payload.get('name')!r}",
            flush=True,
        )
        return None

    club_player_id = player_payload.get("club_player_id") or player_payload.get("clubPlayerId")
    if club_player_id is not None:
        row = db.execute(
            text("""
            SELECT id, metadata
            FROM player_data
            WHERE id = :player_id
            LIMIT 1
            """),
            {"player_id": club_player_id},
        ).mappings().first()
        if row and _is_safe_enterprise_club_candidate(
            dict(row["metadata"] or {}), player_payload, "club_player_id"
        ):
            return row
        if row:
            print(
                "[enterprise_player_pool_report] "
                f"event=club_id_identity_mismatch club_player_id={club_player_id!r} "
                f"name={player_payload.get('name')!r} "
                f"candidate_name={_metadata_text(dict(row['metadata'] or {}), 'player_name', 'name')!r}",
                flush=True,
            )
        else:
            print(
                "[enterprise_player_pool_report] "
                f"event=club_id_stale club_player_id={club_player_id!r} name={player_payload.get('name')!r}",
                flush=True,
            )

    player_id = player_payload.get("playerId") or player_payload.get("player_id")
    world_cup_mode = bool(player_payload.get("worldCupMode") or player_payload.get("world_cup_mode"))

    if player_id:
        try:
            return _resolve_club_player_row(db, str(player_id), world_cup_mode)
        except HTTPException:
            if world_cup_mode:
                raise
            print(
                "[enterprise_player_pool_report] "
                f"event=player_id_stale player_id={player_id!r} name={player_payload.get('name')!r}",
                flush=True,
            )

    player_name = str(player_payload.get("name") or "").strip()
    if not player_name:
        return None

    gender = player_payload.get("gender")
    nationality = player_payload.get("nationality")
    age = player_payload.get("age")
    roles = [role for role in (player_payload.get("roles") or []) if role]
    name_tokens = [token for token in re.split(r"\s+", player_name) if token]
    last_name = re.sub(r"[^\wÀ-ž'-]", "", name_tokens[-1]) if name_tokens else ""
    last_name = last_name if last_name and last_name.lower() != player_name.lower() else None
    attempts = [
        ("name_gender_age", {"name": player_name, "gender": gender, "minAge": age, "maxAge": age}),
        ("name_nationality_gender", {"name": player_name, "nationality": nationality, "gender": gender}),
        ("name_nationality", {"name": player_name, "nationality": nationality}),
        ("last_name_gender_age", {"name": last_name, "gender": gender, "minAge": age, "maxAge": age}),
        ("last_name_nationality", {"name": last_name, "nationality": nationality}),
        ("name_role", {"name": player_name, "position": roles[0] if roles else None}),
        ("last_name_role", {"name": last_name, "position": roles[0] if roles else None}),
        ("name_only", {"name": player_name}),
        ("last_name_only", {"name": last_name}),
    ]

    for stage, filters in attempts:
        search_filters = {key: value for key, value in filters.items() if value not in (None, "", [])}
        search_filters["limit"] = 10
        search_filters["worldCupMode"] = False
        rows = search_players(db, search_filters)
        print(
            "[enterprise_player_pool_report] "
            f"event=club_resolve_fallback stage={stage} name={player_name!r} "
            f"nationality={nationality!r} gender={gender!r} matches={len(rows)}",
            flush=True,
        )
        if not rows:
            continue

        for candidate in rows:
            row = db.execute(
                text("""
                SELECT id, metadata
                FROM player_data
                WHERE id = :player_id
                LIMIT 1
                """),
                {"player_id": candidate["id"]},
            ).mappings().first()
            if not row:
                continue
            if not _is_safe_enterprise_club_candidate(dict(row["metadata"] or {}), player_payload, stage):
                print(
                    "[enterprise_player_pool_report] "
                    f"event=club_resolve_rejected_candidate stage={stage} name={player_name!r} "
                    f"candidate_id={row['id']!r}",
                    flush=True,
                )
                continue
            return row

    return None


def _apply_enterprise_club_row_to_report_payload(
    db: Session,
    player_payload: Dict[str, Any],
    club_row: Any,
) -> Dict[str, Any]:
    metadata = dict(club_row["metadata"] or {})
    next_payload = dict(player_payload)
    sportmonks_player_id = _metadata_int(metadata, "player_id")
    if sportmonks_player_id is not None:
        next_payload["sportmonksPlayerId"] = sportmonks_player_id
        next_payload["player_id"] = str(sportmonks_player_id)
    next_payload["club_player_id"] = int(club_row["id"])
    next_payload["playerId"] = str(club_row["id"])
    next_payload["worldCupMode"] = False
    next_payload["name"] = _metadata_text(metadata, "player_name", "name") or next_payload.get("name")
    next_payload["nationality"] = _metadata_text(metadata, "nationality_name", "nationality") or next_payload.get("nationality")
    next_payload["gender"] = _metadata_text(metadata, "gender") or next_payload.get("gender")
    next_payload["team"] = _metadata_text(metadata, "team_name", "team", "club") or next_payload.get("team")
    next_payload["league"] = _metadata_text(metadata, "league_name", "league") or next_payload.get("league")
    next_payload["age"] = _metadata_int(metadata, "age") or next_payload.get("age")
    next_payload["height"] = _metadata_text(metadata, "height") or next_payload.get("height")
    next_payload["weight"] = _metadata_text(metadata, "weight") or next_payload.get("weight")

    # Contract details are part of the immutable saved-report snapshot so a
    # dashboard reopen never needs to query the current player_data row.
    next_payload["is_on_loan"] = _metadata_bool(metadata, "is_on_loan")
    next_payload["contract_team_id"] = _metadata_int(metadata, "contract_team_id")
    next_payload["contract_team_name"] = _metadata_text(metadata, "contract_team_name")
    next_payload["loan_end_date"] = _metadata_text(metadata, "loan_end_date")
    next_payload["contract_end_date"] = _metadata_text(metadata, "contract_end_date")
    next_payload["end_date"] = _metadata_text(metadata, "end_date")

    roles = _metadata_roles(metadata)
    if roles:
        next_payload["roles"] = roles

    position_counts = metadata.get("position_counts")
    if isinstance(position_counts, dict):
        next_payload["position_counts"] = position_counts
        next_payload["positionCounts"] = position_counts
    position_names_seen = metadata.get("position_names_seen")
    if isinstance(position_names_seen, list):
        next_payload["position_names_seen"] = position_names_seen
        next_payload["positionNamesSeen"] = position_names_seen
    position_count_total = _metadata_int(metadata, "position_count_total")
    if position_count_total is not None:
        next_payload["position_count_total"] = position_count_total
        next_payload["positionCountTotal"] = position_count_total
    primary_position_code = _metadata_text(metadata, "primary_position_code")
    if primary_position_code:
        next_payload["primary_position_code"] = primary_position_code
        next_payload["primaryPositionCode"] = primary_position_code

    try:
        club_potential = reveal_player_potential(db, club_row["id"], False).get("potential")
        club_form = reveal_player_form(db, club_row["id"], False).get("form")
        next_payload["potential"] = club_potential
        next_payload["form"] = club_form
        if player_payload.get("worldCupMode") or player_payload.get("world_cup_mode"):
            print(
                "[enterprise_player_pool_report] "
                f"event=club_score_override club_player_id={club_row['id']} "
                f"potential={club_potential!r} form={club_form!r}",
                flush=True,
            )
    except Exception as exc:
        print(f"[enterprise_player_pool_report] event=club_score_resolve_failed club_player_id={club_row['id']} error={exc}", flush=True)

    return next_payload


def _enterprise_player_pool_report_cache_key(player_payload: Dict[str, Any]) -> str:
    cache_identity = {
        key: player_payload.get(key)
        for key in (
            "name",
            "gender",
            "nationality",
            "team",
            "league",
            "age",
            "height",
            "weight",
        )
        if player_payload.get(key) is not None
    }
    raw = json.dumps(cache_identity, ensure_ascii=False, sort_keys=True, default=str).lower()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"scoutwise:enterprise-player-pool-report:{raw}"))


def _ensure_enterprise_player_pool_report_scores(
    db: Session,
    player_payload: Dict[str, Any],
) -> Dict[str, Any]:
    next_payload = dict(player_payload)
    sportmonks_player_id = _metadata_int(
        {
            "player_id": (
                next_payload.get("sportmonksPlayerId")
                or next_payload.get("sportmonks_player_id")
                or next_payload.get("player_id")
            )
        },
        "player_id",
    )
    score_player_id = None
    if sportmonks_player_id is not None:
        row = db.execute(
            text("""
            SELECT id
            FROM player_data
            WHERE COALESCE(metadata->>'player_id', '') ~ '^[0-9]+([.]0+)?$'
              AND (metadata->>'player_id')::numeric::bigint = :player_id
            LIMIT 1
            """),
            {"player_id": sportmonks_player_id},
        ).mappings().first()
        score_player_id = row["id"] if row else None
    else:
        score_player_id = (
            next_payload.get("club_player_id")
            or next_payload.get("clubPlayerId")
            or next_payload.get("playerId")
        )
    if score_player_id is None:
        return next_payload

    try:
        if next_payload.get("potential") is None:
            next_payload["potential"] = reveal_player_potential(db, score_player_id, False).get("potential")
        if next_payload.get("form") is None:
            next_payload["form"] = reveal_player_form(db, score_player_id, False).get("form")
    except Exception as exc:
        print(
            "[enterprise_player_pool_report] "
            f"event=score_ensure_failed player_id={score_player_id!r} error={exc}",
            flush=True,
        )
    return next_payload


@player_portraits
def _get_or_create_enterprise_player_pool_report_from_payload(
    db: Session,
    *,
    user_id: str,
    lang: str,
    version: int,
    player_payload: Dict[str, Any],
    response_favorite_id: str | None = None,
) -> EnterpriseScoutingReportOut:
    if player_payload.get("clubPlayerId") is not None:
        player_payload["club_player_id"] = player_payload.pop("clubPlayerId")

    club_row = _resolve_enterprise_player_pool_report_club_row(db, player_payload)
    if club_row is not None:
        player_payload = _apply_enterprise_club_row_to_report_payload(db, player_payload, club_row)
    elif player_payload.get("worldCupMode"):
        raise HTTPException(status_code=404, detail="Matching club player not found")
    player_payload = _ensure_enterprise_player_pool_report_scores(db, player_payload)

    name = str(player_payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Player name is required")

    cache_key = _enterprise_player_pool_report_cache_key(player_payload)
    outward_favorite_id = response_favorite_id or cache_key
    row = db.execute(
        text("""
        SELECT id, status, content, content_json, language, version, player_payload,
               (status='processing' AND updated_at<NOW()-INTERVAL '30 minutes') AS stale
        FROM enterprise_player_pool_scouting_reports
        WHERE user_id = :user_id
          AND cache_key = :cache_key
          AND COALESCE(language, 'en') = :lang
          AND version = :version
        LIMIT 1
        """),
        {"user_id": user_id, "cache_key": cache_key, "lang": lang, "version": version},
    ).mappings().first()

    if row:
        if row["status"] == "failed" or row.get("stale"):
            db.execute(text("DELETE FROM enterprise_player_pool_scouting_reports WHERE id = :id"), {"id": row["id"]})
            db.commit()
            row = None
        elif row["status"] == "ready":
            content_json = row["content_json"] if isinstance(row["content_json"], dict) else {}
            player_card = content_json.get("player_card") if isinstance(content_json, dict) else {}
            player_card = player_card if isinstance(player_card, dict) else {}
            missing_requested_score = any(
                player_payload.get(score_key) is not None and player_card.get(score_key) in (None, "")
                for score_key in ("potential", "form")
            )
            if missing_requested_score:
                db.execute(text("DELETE FROM enterprise_player_pool_scouting_reports WHERE id = :id"), {"id": row["id"]})
                db.commit()
                row = None
            else:
                return {
                    "favorite_player_id": outward_favorite_id,
                    "status": row["status"],
                    "content": row["content"],
                    "content_json": with_scouting_phase_evidence(sanitize_percentages(row["content_json"])),
                    "language": row["language"],
                    "version": row["version"],
                }
        else:
            return {
                "favorite_player_id": outward_favorite_id,
                "status": row["status"],
                "content": row["content"],
                "content_json": with_scouting_phase_evidence(sanitize_percentages(row["content_json"])),
                "language": row["language"],
                "version": row["version"],
            }

    with meter_usage(db, user_id, "scout_report", f"{cache_key}:{lang}") as usage:
        report_id = str(uuid.uuid4())
        def save_partial(content):
            db.execute(text("""INSERT INTO enterprise_player_pool_scouting_reports
                (id,user_id,cache_key,status,language,version,player_name,player_payload,content,content_json,created_at,updated_at)
                VALUES (:id,:user_id,:key,'processing',:lang,:version,:name,CAST(:player AS jsonb),:narrative,CAST(:content AS jsonb),NOW(),NOW())
                ON CONFLICT (user_id,cache_key,language,version) DO UPDATE SET
                  content=EXCLUDED.content,content_json=EXCLUDED.content_json,updated_at=NOW()
                WHERE enterprise_player_pool_scouting_reports.status='processing'"""),
                {'id': report_id, 'user_id': user_id, 'key': cache_key, 'lang': lang, 'version': version,
                 'name': name, 'player': json.dumps(player_payload, default=str),
                 'narrative': content.get('report_text', ''), 'content': json.dumps(content, default=str)})
            db.commit()
        configure_progress(lambda content: {
            'favorite_player_id': outward_favorite_id, 'status': 'processing',
            'content': content.get('report_text', ''), 'content_json': content, 'language': lang, 'version': version,
        }, save_partial)
        try:
            generated = generate_report_content(
                db,
                favorite_id=cache_key,
                lang=lang,
                version=version,
                player_identity=player_payload,
            )
            db.execute(
                text("""
                INSERT INTO enterprise_player_pool_scouting_reports (
                    id, user_id, cache_key, status, language, version,
                    player_name, player_payload, content, content_json,
                    ready_at, created_at, updated_at
                )
                VALUES (
                    :id, :user_id, :cache_key, 'ready', :lang, :version,
                    :player_name, CAST(:player_payload AS jsonb), :content, CAST(:content_json AS jsonb),
                    NOW(), NOW(), NOW()
                )
                ON CONFLICT (user_id, cache_key, language, version)
                DO UPDATE SET
                    status = 'ready',
                    player_name = EXCLUDED.player_name,
                    player_payload = EXCLUDED.player_payload,
                    content = EXCLUDED.content,
                    content_json = EXCLUDED.content_json,
                    error = NULL,
                    ready_at = NOW(),
                    updated_at = NOW()
                """),
                {
                    "id": report_id,
                    "user_id": user_id,
                    "cache_key": cache_key,
                    "lang": lang,
                    "version": version,
                    "player_name": name,
                    "player_payload": json.dumps(player_payload, ensure_ascii=False, default=str),
                    "content": generated["content"],
                    "content_json": json.dumps(generated["content_json"], ensure_ascii=False, default=str),
                },
            )
            commit_usage_work(db, usage)
            return {
                "favorite_player_id": outward_favorite_id,
                "status": "ready",
                "content": generated["content"],
                "content_json": generated["content_json"],
                "language": lang,
                "version": version,
            }
        except Exception as exc:
            db.rollback()
            print(f"[enterprise_player_pool_report] event=failed user_id={user_id} player={name!r} error={exc}", flush=True)
            try:
                db.execute(
                    text("""
                    INSERT INTO enterprise_player_pool_scouting_reports (
                        id, user_id, cache_key, status, language, version,
                        player_name, player_payload, error, created_at, updated_at
                    )
                    VALUES (
                        :id, :user_id, :cache_key, 'failed', :lang, :version,
                        :player_name, CAST(:player_payload AS jsonb), :error, NOW(), NOW()
                    )
                    ON CONFLICT (user_id, cache_key, language, version)
                    DO UPDATE SET
                        status = 'failed',
                        player_name = EXCLUDED.player_name,
                        player_payload = EXCLUDED.player_payload,
                        error = EXCLUDED.error,
                        updated_at = NOW()
                    """),
                    {
                        "id": report_id,
                        "user_id": user_id,
                        "cache_key": cache_key,
                        "lang": lang,
                        "version": version,
                        "player_name": name,
                        "player_payload": json.dumps(player_payload, ensure_ascii=False, default=str),
                        "error": str(exc),
                    },
                )
                db.commit()
            except Exception:
                db.rollback()
            raise HTTPException(status_code=500, detail="Report generation failed") from exc


SCOUT_REPORT_VERSION = 16


@app.get("/player-pool/report-statuses")
def player_report_statuses(user_id: str = Depends(require_auth),
                           accept_language: str | None = Header(default=None),
                           db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT COALESCE(player_payload->>'sportmonksPlayerId', player_payload->>'player_id') AS provider,
               COALESCE(player_payload->>'club_player_id', player_payload->>'playerId') AS club,
               status
        FROM enterprise_player_pool_scouting_reports
        WHERE user_id = :uid AND COALESCE(language, 'en') = :lang AND version = :version
          AND (status = 'ready' OR (status = 'processing' AND updated_at >= NOW() - INTERVAL '30 minutes'))
        ORDER BY updated_at
    """), {"uid": user_id, "lang": normalize_lang(accept_language) or "en",
           "version": SCOUT_REPORT_VERSION}).mappings()
    statuses = {}
    for row in rows:
        for key in ("provider", "club"):
            if row[key]:
                statuses[f"{key}:{row[key]}"] = row["status"]
    return statuses


@app.post("/player-pool/report", response_model=EnterpriseScoutingReportOut)
def create_enterprise_player_pool_report(
    payload: EnterpriseScoutingReportIn,
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
    request: Request = None,
):
    if streaming_requested(request):
        return stream_report(lambda db: create_enterprise_player_pool_report(payload, user_id, accept_language, db))
    lang = normalize_lang(accept_language) or "en"
    version = SCOUT_REPORT_VERSION
    player_payload = payload.model_dump(exclude_none=True)
    return _get_or_create_enterprise_player_pool_report_from_payload(
        db,
        user_id=user_id,
        lang=lang,
        version=version,
        player_payload=player_payload,
    )


@app.post("/favorite-players/{favorite_id}/report", response_model=EnterpriseScoutingReportOut)
def get_or_create_enterprise_scouting_report(
    favorite_id: str,
    background_tasks: BackgroundTasks,
    payload: EnterpriseScoutingReportIn = Body(default=EnterpriseScoutingReportIn()),
    user_id: str = Depends(require_auth),
    accept_language: str | None = Header(default=None),
    db: Session = Depends(get_db),
    request: Request = None,
):
    if streaming_requested(request):
        return stream_report(lambda db: get_or_create_enterprise_scouting_report(favorite_id, background_tasks, payload, user_id, accept_language, db))
    lang = normalize_lang(accept_language) or "en"
    version = SCOUT_REPORT_VERSION

    favorite_row = _get_owned_enterprise_favorite(db, favorite_id, user_id)
    player_payload = _enterprise_favorite_identity(favorite_row)
    incoming_payload = payload.model_dump(exclude_none=True)
    for protected_identity_key in (
        "playerId",
        "player_id",
        "sportmonksPlayerId",
        "sportmonks_player_id",
        "clubPlayerId",
        "club_player_id",
        "name",
    ):
        incoming_payload.pop(protected_identity_key, None)
    player_payload.update(incoming_payload)

    club_row = _resolve_enterprise_player_pool_report_club_row(db, player_payload)
    if club_row is not None:
        player_payload = _apply_enterprise_club_row_to_report_payload(db, player_payload, club_row)
        try:
            favorite_values = _favorite_values_from_club_row(
                club_row,
                player_payload.get("potential"),
                player_payload.get("form"),
            )
            db.execute(
                text("""
                UPDATE enterprise_favorite_players
                SET player_id = :player_id,
                    player_name = :player_name,
                    club_player_id = :club_player_id,
                    name = :name,
                    nationality = :nationality,
                    age = :age,
                    potential = :potential,
                    form = :form,
                    gender = :gender,
                    height = :height,
                    weight = :weight,
                    team = :team,
                    league = :league,
                    roles_json = CAST(:roles_json AS jsonb)
                WHERE id = :id
                  AND user_id = :user_id
                """),
                {
                    "id": favorite_id,
                    "user_id": user_id,
                    "player_id": str(favorite_values["player_id"]) if favorite_values["player_id"] is not None else None,
                    "player_name": favorite_values["name"],
                    "club_player_id": favorite_values["club_player_id"],
                    "name": favorite_values["name"],
                    "nationality": favorite_values["nationality"],
                    "age": favorite_values["age"],
                    "potential": favorite_values["potential"],
                    "form": favorite_values["form"],
                    "gender": favorite_values["gender"],
                    "height": favorite_values["height"],
                    "weight": favorite_values["weight"],
                    "team": favorite_values["team"],
                    "league": favorite_values["league"],
                    "roles_json": json.dumps(favorite_values["roles"], ensure_ascii=False),
                },
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            print(
                "[enterprise_report] "
                f"event=favorite_refresh_failed favorite_id={favorite_id} error={exc}",
                flush=True,
            )
    else:
        player_payload = _ensure_enterprise_player_pool_report_scores(db, player_payload)

    return _get_or_create_enterprise_player_pool_report_from_payload(
        db,
        user_id=user_id,
        lang=lang,
        version=version,
        player_payload=player_payload,
        response_favorite_id=favorite_id,
    )


@app.delete("/favorite-players/{favorite_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_enterprise_favorite_player(
    favorite_id: str,
    user_id: str = Depends(require_auth),
    db: Session = Depends(get_db),
):
    db.execute(
        text("""
        DELETE FROM enterprise_favorite_players
        WHERE id = :favorite_id
          AND user_id = :user_id
        """),
        {"favorite_id": favorite_id, "user_id": user_id},
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.on_event("startup")
def start_league_insights_worker():
    start_worker()


@app.on_event("shutdown")
def stop_league_insights_worker():
    stop_worker()


@app.post("/league-insights")
def league_insights(payload: LeagueInsightsIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from standings_module.analysis_access import account_analysis
    try:
        if enterprise_account_access(db, user_id) == "individual":
            return account_analysis(db, user_id, payload)
        return request_summary(db, payload.leagueId, payload.seasonId, payload.periodStart, payload.scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc



@app.get("/league-saved-views")
def league_saved_views(user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from standings_module.saved_views import list_views
    return list_views(db, user_id)


@app.post("/league-saved-views")
def save_league_view(payload: LeagueSavedViewIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from standings_module.saved_views import save_view
    try:
        return save_view(db, user_id, payload.name.strip(), payload.model_dump(exclude={'name'}))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/league-saved-views/{view_id}")
def delete_league_view(view_id: uuid.UUID, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from standings_module.saved_views import delete_view
    delete_view(db, user_id, view_id)
    return {"ok": True}


@app.post("/league-player-rankings")
def league_player_rankings(payload: LeaguePlayerRankingsIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    from standings_module.player_rankings import request_rankings
    if payload.limit > 100 and not (payload.exportRows and payload.preset):
        raise HTTPException(status_code=422, detail="Ranking page limit is 100")
    try:
        if enterprise_account_access(db, user_id) == "individual":
            from standings_module.analysis_access import account_rankings
            return account_rankings(db, user_id, payload)
        return request_rankings(db, payload.leagueId, payload.seasonId, payload.scope,
                                payload.metric, payload.mode, payload.direction, payload.offset, payload.limit, payload.periodStart,
                                preset=payload.preset, team_id=payload.teamId, columns=payload.columns,
                                query=payload.query, cell_context=payload.cellContext, averages=payload.averages,
                                standouts=payload.standouts, export_rows=payload.exportRows)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/league-insights/players/{player_id}")
def league_insights_player(player_id: int, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    del user_id
    if player_id <= 0:
        raise HTTPException(status_code=422, detail="Invalid player ID")
    player = player_profile(db, player_id)
    if player is None:
        raise HTTPException(status_code=404, detail="This player is not yet available in the player pool")
    return player
