"""Database-only coach search. Sportmonks is used only by the explicit sync command."""
from datetime import date

from pydantic import BaseModel, Field
from coach_pool_module.portraits import choose_portrait
from sqlalchemy import text

from match_analysis_module.current_leagues import load_current_teams, fold


MAX_SEARCH_RESULTS = 500


class CoachPoolSearchIn(BaseModel):
    coach: str = Field(default='', max_length=120)
    coachId: int | None = Field(default=None, gt=0)
    teamId: int | None = Field(default=None, gt=0)
    leagueId: int | None = Field(default=None, gt=0)
    suggestionLimit: int | None = Field(default=None, ge=1, le=100)


class CoachPoolRow(BaseModel):
    id: str
    coachId: int
    name: str
    imageUrl: str | None = None
    nationality: str
    nationalityImageUrl: str | None = None
    dateOfBirth: str
    age: int | None = None
    teamId: int | None = None
    team: str
    teamImageUrl: str | None = None
    leagueId: int | None = None
    league: str
    country: str
    appointmentStart: str
    appointmentEnd: str


# Appointments with no recorded date can still be current according to the directory.
CURRENT_APPOINTMENT = """
    appointment->>'active' = 'true'
    AND appointment->>'team_id' ~ '^[1-9][0-9]*$'
    AND (NULLIF(LEFT(appointment->>'start', 10), '') IS NULL OR LEFT(appointment->>'start', 10) <= :today)
    AND (NULLIF(LEFT(appointment->>'end', 10), '') IS NULL OR LEFT(appointment->>'end', 10) >= :today)
"""


def load_coach_profiles(db, filters, team_ids):
    if team_ids is not None and not team_ids:
        return []
    query = fold(filters.coach)
    # LIKE metacharacters in coach names are literal.
    pattern = query.replace('!', '!!').replace('%', '!%').replace('_', '!_')
    records = db.execute(text(f"""
        SELECT coach_name, image_url, image_status, custom_image_url, profile_data, current.appointments
        FROM public.enterprise_coach_images
        CROSS JOIN LATERAL (
            SELECT COALESCE(jsonb_agg(appointment ORDER BY appointment->>'start' DESC NULLS LAST), '[]'::jsonb) AS appointments
            FROM jsonb_array_elements(COALESCE(profile_data->'teams', '[]'::jsonb)) appointment
            WHERE {CURRENT_APPOINTMENT}
              AND (:filter_teams = false OR appointment->>'team_id' = ANY(CAST(:team_ids AS text[])))
        ) current
        WHERE (:coach_id IS NULL OR coach_id = :coach_id)
          AND (:query = '' OR search_text LIKE :pattern ESCAPE '!')
          AND (:filter_teams = false OR jsonb_array_length(current.appointments) > 0)
        ORDER BY CASE
            WHEN :query = '' THEN 0
            WHEN regexp_replace(normalize(lower(translate(coach_name, 'İı', 'Ii')), NFD), U&'[\\0300-\\036f]', '', 'g') = :query THEN 0
            WHEN regexp_replace(normalize(lower(translate(coach_name, 'İı', 'Ii')), NFD), U&'[\\0300-\\036f]', '', 'g') LIKE :prefix ESCAPE '!' THEN 1
            WHEN search_text LIKE :prefix ESCAPE '!' OR search_text LIKE :word_prefix ESCAPE '!' THEN 2
            ELSE 3 END, coach_name, coach_id
        LIMIT :limit
    """), {
        'coach_id': filters.coachId, 'today': date.today().isoformat(),
        'query': query, 'pattern': f'%{pattern}%', 'prefix': f'{pattern}%', 'word_prefix': f'% {pattern}%',
        'filter_teams': team_ids is not None, 'team_ids': [str(tid) for tid in team_ids or []],
        'limit': filters.suggestionLimit or MAX_SEARCH_RESULTS + 1,
    }).mappings().all()
    if filters.suggestionLimit is None and len(records) > MAX_SEARCH_RESULTS:
        raise ValueError('Too many coaches matched. Please narrow your search.')
    return [
        {**record['profile_data'], 'display_name': record['coach_name'], 'current_appointments': record['appointments'],
         'image_path': choose_portrait(record['image_url'] if record['image_status'] == 'available' else None, record['custom_image_url'])}
        for record in records
    ]


def coach_filter_options(db, coach_id=None):
    contexts = {int(team['team_id']): team for team in load_current_teams(db)}
    rows = db.execute(text(f"""
        SELECT DISTINCT CAST(appointment->>'team_id' AS bigint) AS team_id, appointment#>>'{{team,name}}' AS team_name
        FROM public.enterprise_coach_images
        CROSS JOIN LATERAL jsonb_array_elements(COALESCE(profile_data->'teams', '[]'::jsonb)) appointment
        WHERE (:coach_id IS NULL OR coach_id = :coach_id) AND {CURRENT_APPOINTMENT}
        ORDER BY team_id, team_name
    """), {'coach_id': coach_id, 'today': date.today().isoformat()}).mappings()
    teams, leagues = {}, {}
    for row in rows:
        tid = row['team_id']
        context = contexts.get(tid) or {}
        name = context.get('team_name') or row['team_name']
        if not name:
            continue
        lid = context.get('league_id')
        teams.setdefault(tid, {'id': tid, 'name': name, 'leagueIds': [lid] if lid is not None else []})
        if lid is not None:
            leagues[lid] = {'id': lid, 'name': context['league_name'], 'country': context['league_country_name'] or ''}
    return {
        'teamChoices': sorted(teams.values(), key=lambda team: (fold(team['name']), team['id'])),
        'leagueChoices': sorted(leagues.values(), key=lambda league: (fold(league['country']), fold(league['name']))),
    }


def _row(coach, appointment, team, context):
    birthday = coach.get('date_of_birth') or ''
    try:
        born = date.fromisoformat(birthday)
        today = date.today()
        age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    except ValueError:
        age = None
    nationality = coach.get('nationality') or coach.get('country') or {}
    image = coach.get('image_path')
    return {
        'id': f"{coach['id']}:{team.get('id') or 0}", 'coachId': coach['id'],
        'name': coach.get('display_name') or coach.get('name') or coach.get('common_name') or '',
        'imageUrl': image if image and 'placeholder' not in image.lower() else None,
        'nationality': nationality.get('name') or '', 'nationalityImageUrl': nationality.get('image_path'),
        'dateOfBirth': birthday, 'age': age, 'teamId': team.get('id'), 'team': team.get('name') or '',
        'teamImageUrl': team.get('image_path'), 'leagueId': context.get('league_id'),
        'league': context.get('league_name') or '', 'country': context.get('league_country_name') or '',
        'appointmentStart': appointment.get('start') or '', 'appointmentEnd': appointment.get('end') or '',
    }


def search_coaches(db, filters: CoachPoolSearchIn):
    query = filters.coach.strip()
    if not (filters.coachId or filters.teamId or filters.leagueId or len(query) >= 2):
        raise ValueError('Select a team or league, or enter at least two characters of a coach name.')
    # Name suggestions and team-only browsing do not require a scan of player league membership.
    contexts = {} if filters.suggestionLimit and not filters.leagueId else {
        int(team['team_id']): team for team in load_current_teams(db)
    }
    if filters.leagueId:
        team_ids = [tid for tid, context in contexts.items()
                    if (not filters.teamId or tid == filters.teamId) and context['league_id'] == filters.leagueId]
    else:
        team_ids = [filters.teamId] if filters.teamId else None
    coaches = load_coach_profiles(db, filters, team_ids)
    result = {}
    for coach in coaches:
        appointments = coach['current_appointments']
        if not appointments:
            row = _row(coach, {}, {}, {})
            result[row['id']] = row
            continue
        # The newest verified appointment wins when the import has duplicate club entries.
        for appointment in appointments[:1] if filters.suggestionLimit else appointments:
            tid = int(appointment['team_id'])
            context = contexts.get(tid) or {}
            team = {**(appointment.get('team') or {}), 'id': tid}
            if not team.get('name'):
                team['name'] = context.get('team_name') or ''
            row = _row(coach, appointment, team, context)
            result.setdefault(row['id'], row)
    return list(result.values())
