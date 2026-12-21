"""Resolve player photos on read without changing saved report snapshots."""
from functools import wraps
from inspect import signature
from pydantic import BaseModel
from sqlalchemy import text

PHOTO_FIELDS = ('player_image_url', 'playerImageUrl', 'imageUrl', 'image_url', 'image_path')


def player_id(row):
    for key in ('sportmonksPlayerId', 'sportmonks_player_id', 'player_id', 'playerId'):
        value = str(row.get(key) or '')
        if value.isdecimal() and len(value) <= 18 and int(value):
            return int(value)
    return None


def resolve_players(db, result, player_payload=None):
    """Collect explicit player identities only. Team and coach IDs never qualify."""
    targets = {}

    def visit(node, context=''):
        if isinstance(node, (list, tuple)):
            for child in node:
                visit(child, context)
        elif isinstance(node, dict):
            # Sportmonks coach records also carry a former player_id.
            if context in ('coaches', 'coach', 'coach_payload', 'coachPayload'):
                return
            fields = [key for key in PHOTO_FIELDS if key in node]
            pid = player_id(node) if fields else None
            if fields and not pid and context in ('players', 'player') and 'id' in node:
                # Coach profile player lists use plain Sportmonks IDs.
                if 'role' in node and 'minutes' in node:
                    pid = player_id({'player_id': node['id']})
            if pid:
                targets[id(node)] = (pid, fields)
            for key, child in node.items():
                if isinstance(child, (dict, list, tuple)):
                    visit(child, key)

    data = result.model_dump() if isinstance(result, BaseModel) else result
    if not isinstance(data, (dict, list, tuple)):
        return result
    visit(data)
    if player_payload and isinstance(data, dict):
        card = (data.get('content_json') or {}).get('player_card')
        if isinstance(card, dict):
            pid = player_id(player_payload) or player_id(card)
            if pid:
                targets[id(card)] = (pid, ['image_url', 'imageUrl'])
    if not targets:
        return result
    ids = list({pid for pid, _ in targets.values()})
    urls = dict(db.execute(text("""
        SELECT player_id, image_url FROM enterprise_player_portraits
        WHERE player_id = ANY(CAST(:ids AS bigint[])) AND image_status = 'available'
    """), {'ids': ids}).all())

    def replace(node):
        if isinstance(node, list):
            return [replace(v) for v in node]
        if isinstance(node, tuple):
            return tuple(replace(v) for v in node)
        if not isinstance(node, dict):
            return node
        out = {k: replace(v) if isinstance(v, (dict, list, tuple)) else v for k, v in node.items()}
        if id(node) in targets:
            pid, fields = targets[id(node)]
            for key in fields:
                if pid in urls:
                    out[key] = urls[pid]
                elif 'placeholder' in str(node.get(key)).lower():
                    out[key] = None
        return out

    resolved = replace(data)
    if isinstance(result, BaseModel):
        return type(result).model_validate(resolved)
    return resolved


def player_portraits(handler):
    """Apply once to a completed response, including results inside streaming jobs."""
    params = signature(handler, eval_str=True)

    @wraps(handler)
    def wrapped(*args, **kwargs):
        bound = params.bind(*args, **kwargs)
        result = handler(*args, **kwargs)
        return resolve_players(bound.arguments['db'], result, bound.arguments.get('player_payload'))

    wrapped.__signature__ = params
    return wrapped
