"""Admit changing source feeds with immutable batch contents and row quarantine."""
import json
import re
from datetime import date

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import semantics

KEY = re.compile(r'[a-z0-9][a-z0-9_.-]{0,55}\Z')
MAX_REV = 2**53 - 1


def identifier(value, field):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f'{field} must be a lowercase identifier of up to 56 characters')
    return value


def integer(value, name, low=0, high=MAX_REV):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{name} must be an integer between {low} and {high}')
    return value


def text(value, field, length=140):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= length:
        raise ValueError(f'{field} must contain 1–{length} characters')
    if any(not c.isprintable() for c in value):
        raise ValueError(f'{field} contains control characters')
    return value.strip()


def calendar(value, field):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f'{field} must be YYYY-MM-DD')
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f'{field} must be a valid calendar date') from exc
    if parsed.isoformat() != value:
        raise ValueError(f'{field} must be YYYY-MM-DD')
    return parsed


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS feed_delivery(
        edition TEXT PRIMARY KEY, digest TEXT NOT NULL, source TEXT NOT NULL,
        accepted INTEGER NOT NULL DEFAULT 0, rejected INTEGER NOT NULL DEFAULT 0,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS feed_line(
        edition TEXT NOT NULL REFERENCES feed_delivery(edition), position INTEGER NOT NULL,
        entity TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT,
        PRIMARY KEY(edition,position), UNIQUE(edition,entity)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS feed_rejection(
        edition TEXT NOT NULL REFERENCES feed_delivery(edition), position INTEGER NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY(edition,position)
    ) WITHOUT ROWID''')


def lookup(db, edition):
    row = db.execute('SELECT * FROM feed_delivery WHERE edition=?', (edition,)).fetchone()
    if row is None:
        raise ServiceError(404, 'edition_missing', 'Source edition was not found')
    return dict(row)


def clean(raw):
    if not isinstance(raw, dict):
        raise ValueError('invalid_source_line')
    entity = identifier(raw.get('id'), 'id')
    revision = integer(raw.get('revision'), 'revision', 1)
    operation = raw.get('operation', 'upsert')
    if operation == 'withdraw' and set(raw) == {'id', 'revision', 'operation'}:
        return entity, revision, None
    if operation != 'upsert':
        raise ValueError('invalid_source_operation')
    payload = semantics.clean(raw)
    scope = semantics.scope(payload)
    if not isinstance(scope, str) or not 1 <= len(scope) <= 60:
        raise ValueError('record scope is out of range')
    return entity, revision, encode(payload)


def stage(db, data):
    edition = identifier(data.get('edition'), 'edition')
    source = text(data.get('source'), 'source')
    entries = data.get('entries')
    if not isinstance(entries, list) or not 1 <= len(entries) <= 180:
        raise ValueError('entries must contain 1–180 source lines')
    digest = payload_hash({'source': source, 'entries': entries})
    former = db.execute('SELECT digest FROM feed_delivery WHERE edition=?', (edition,)).fetchone()
    if former:
        if former['digest'] != digest:
            raise ServiceError(409, 'edition_conflict', 'Source edition already identifies other contents')
        return lookup(db, edition)
    db.execute('INSERT INTO feed_delivery(edition,digest,source) VALUES(?,?,?)', (edition, digest, source))
    seen = set()
    accepted = 0
    for index, entry in enumerate(entries, 1):
        try:
            entity, revision, payload = clean(entry)
            if entity in seen:
                raise ValueError('duplicate_source_id')
        except (ValueError, ArithmeticError) as problem:
            db.execute('INSERT INTO feed_rejection VALUES(?,?,?)', (edition, index, str(problem)))
            continue
        seen.add(entity)
        db.execute('INSERT INTO feed_line VALUES(?,?,?,?,?)', (edition, index, entity, revision, payload))
        accepted += 1
    db.execute('UPDATE feed_delivery SET accepted=?,rejected=? WHERE edition=?', (accepted, len(entries) - accepted, edition))
    return lookup(db, edition)


def rejection_report(db, data):
    edition = identifier(data.get('edition'), 'edition')
    shipment = lookup(db, edition)
    after = integer(data.get('after', 0), 'after', 0, 180)
    limit = integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT position,reason FROM feed_rejection WHERE edition=? AND position>?
        ORDER BY position LIMIT ?''', (edition, after, limit + 1)).fetchall()
    return dict(shipment, rejections=[dict(row) for row in rows[:limit]],
                next_after=rows[limit - 1]['position'] if len(rows) > limit else None)


def line_at(db, data):
    edition = identifier(data.get('edition'), 'edition')
    lookup(db, edition)
    position = integer(data.get('position'), 'position', 1, 180)
    row = db.execute('SELECT entity,revision,payload FROM feed_line WHERE edition=? AND position=?', (edition, position)).fetchone()
    if row is None:
        raise ServiceError(404, 'line_missing', 'Accepted source line was not found')
    return {'edition': edition, 'position': position, 'id': row['entity'], 'revision': row['revision'],
            'record': json.loads(row['payload']) if row['payload'] is not None else None}


def manifest(db, data):
    edition = identifier(data.get('edition'), 'edition')
    delivered = lookup(db, edition)
    rows = db.execute('SELECT entity,revision,payload FROM feed_line WHERE edition=? ORDER BY position', (edition,)).fetchall()
    scopes = {}
    removals = []
    for row in rows:
        if row['payload'] is None:
            removals.append({'id': row['entity'], 'revision': row['revision']})
        else:
            scope = semantics.scope(json.loads(row['payload']))
            scopes[scope] = scopes.get(scope, 0) + 1
    return {'edition': edition, 'digest': delivered['digest'], 'scopes': dict(sorted(scopes.items())), 'withdrawals': removals}
