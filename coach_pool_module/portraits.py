"""Resolve coach photos on read, without rewriting historical report snapshots."""
from time import monotonic
from sqlalchemy import text
from match_analysis_module.current_leagues import fold

_cache = (0.0, {}, {})


def usable(url):
    return isinstance(url, str) and bool(url.strip()) and 'placeholder' not in url.lower()


def choose_portrait(provider, custom=None):
    return next((url for url in (provider, custom) if usable(url)), None)


def portrait(db, coach_id, name, saved):
    global _cache
    if usable(saved) and '/scoutwise-coach-portraits/' not in saved:
        return saved
    if not coach_id and not name:
        return choose_portrait(saved)
    expires, ids, names = _cache
    if monotonic() >= expires:
        # Include namesakes without photos so an ambiguous historical name never
        # acquires another person's image. Only a single lookup per cache period.
        rows = db.execute(text("""
            SELECT coach_id, coach_name,
                   CASE WHEN image_status='available' THEN image_url END,
                   custom_image_url
            FROM public.enterprise_coach_images
        """))
        ids, names = {}, {}
        for key, display, provider, custom in rows:
            url = choose_portrait(provider, custom)
            if url:
                ids[str(key)] = url
            normalized = fold(display or '')
            names[normalized] = None if normalized in names else url
        _cache = (monotonic() + 300, ids, names)
    url = ids.get(str(coach_id)) if coach_id else names.get(fold(name or ''))
    return choose_portrait(url, saved)


def coach_payload(db, coach, coach_id=None):
    return {**coach, 'imageUrl': portrait(db, coach_id or coach.get('coachId'), coach.get('name'),
                                          coach.get('imageUrl') or coach.get('image_url'))}


def team_payload(db, team):
    return {**team, 'coachImageUrl': portrait(db, team.get('coachId'), team.get('coachName'),
                                              team.get('coachImageUrl'))}


def with_coach_portraits(db, content):
    result = dict(content)
    if content.get('teams'):
        result['teams'] = [
            {**team, 'coach_image_url': portrait(db, team.get('coach_id'), team.get('coach_name'),
                                                team.get('coach_image_url'))}
            if team.get('coach_name') else team for team in content['teams']
        ]
    if content.get('coaches'):
        result['coaches'] = [
            {**coach, 'image_path': portrait(db, coach.get('id') or (coach.get('meta') or {}).get('coach_id'),
                                           coach.get('display_name') or coach.get('name'), coach.get('image_path'))}
            if isinstance(coach, dict) else coach for coach in content['coaches']
        ]
    return result
