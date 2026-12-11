"""Fold deliveries into versioned source indexes with per-entity revision fences."""
import json

from ..errors import ServiceError
from . import intake, semantics


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS import_commit(
        generation INTEGER PRIMARY KEY, edition TEXT REFERENCES feed_delivery(edition),
        from_generation INTEGER REFERENCES import_commit(generation),
        restored_from INTEGER REFERENCES import_commit(generation), reason TEXT NOT NULL,
        applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(edition)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS source_revision(
        entity TEXT NOT NULL, generation INTEGER NOT NULL REFERENCES import_commit(generation),
        revision INTEGER NOT NULL, evidence_revision INTEGER NOT NULL, scope TEXT, payload TEXT, edition TEXT REFERENCES feed_delivery(edition),
        PRIMARY KEY(entity,generation)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS source_timeline ON source_revision(generation,entity)')
    db.execute('''CREATE TABLE IF NOT EXISTS import_omission(
        generation INTEGER NOT NULL REFERENCES import_commit(generation), entity TEXT NOT NULL,
        incoming INTEGER NOT NULL, current_revision INTEGER NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(generation,entity)
    ) WITHOUT ROWID''')


def head(db):
    return db.execute('SELECT COALESCE(MAX(generation),0) FROM import_commit').fetchone()[0]


def generation(db, value=None):
    if value is None:
        return head(db)
    intake.integer(value, 'generation', 1)
    if not db.execute('SELECT 1 FROM import_commit WHERE generation=?', (value,)).fetchone():
        raise ServiceError(404, 'generation_missing', 'Published generation was not found')
    return value


def latest(db, number, include_tombstones=False):
    rows = db.execute('''SELECT r.* FROM source_revision r JOIN (
        SELECT entity,MAX(generation) AS generation FROM source_revision
        WHERE generation<=? GROUP BY entity
    ) AS picked USING(entity,generation) ORDER BY r.entity''', (number,)).fetchall()
    return {row['entity']: row for row in rows if include_tombstones or row['payload'] is not None}


def row_to_record(row):
    return dict(json.loads(row['payload']), id=row['entity'], source_revision=row['evidence_revision'], edition=row['edition'])


def view(db, number, scope=None):
    rows = latest(db, number)
    return [row_to_record(row) for row in rows.values() if scope is None or row['scope'] == scope]


def ensure_head(db, data):
    expected = intake.integer(data.get('expected_generation'), 'expected_generation')
    if expected != head(db):
        raise ServiceError(409, 'head_moved', 'Reload the current publication generation')
    return expected


def append(db, edition, previous, restored, reason):
    number = previous + 1
    db.execute('INSERT INTO import_commit(generation,edition,from_generation,restored_from,reason) VALUES(?,?,?,?,?)',
               (number, edition, previous or None, restored, reason))
    return number


def write(db, number, entity, revision, payload, origin, evidence_revision=None):
    key = semantics.scope(json.loads(payload)) if payload is not None else None
    db.execute('INSERT INTO source_revision VALUES(?,?,?,?,?,?,?)',
               (entity, number, revision, revision if evidence_revision is None else evidence_revision, key, payload, origin))


def project(db, data):
    previous = ensure_head(db, data)
    edition = intake.identifier(data.get('edition'), 'edition')
    item = intake.lookup(db, edition)
    if item['accepted'] == 0:
        raise ServiceError(409, 'no_usable_source', 'No usable entries in this edition')
    if db.execute('SELECT 1 FROM import_commit WHERE edition=?', (edition,)).fetchone():
        raise ServiceError(409, 'edition_already_projected', 'This edition already has a publication generation')
    number = append(db, edition, previous, None, 'source delivery')
    rows = latest(db, previous, include_tombstones=True)
    lines = db.execute('SELECT * FROM feed_line WHERE edition=? ORDER BY position', (edition,)).fetchall()
    changed = skipped = 0
    for row in lines:
        entity = row['entity']
        fallback = rows.get(entity)
        revision = fallback['revision'] if fallback is not None else 0
        if row['revision'] <= revision:
            why = 'duplicate_revision' if row['revision'] == revision and row['payload'] == fallback['payload'] else 'revision_fence'
            db.execute('INSERT INTO import_omission VALUES(?,?,?,?,?)', (number, entity, row['revision'], revision, why))
            skipped += 1
            continue
        write(db, number, entity, row['revision'], row['payload'], edition)
        changed += 1
    if len(latest(db, number)) > 3200:
        raise ServiceError(422, 'source_scope_capacity', 'Partition the source catalog before publication')
    return {'generation': number, 'edition': edition, 'applied': changed, 'ignored': skipped}


def restore(db, data):
    previous = ensure_head(db, data)
    selected = generation(db, intake.integer(data.get('generation'), 'generation', 1))
    if selected >= previous:
        raise ServiceError(409, 'restore_target', 'Choose an earlier generation')
    reason = intake.text(data.get('reason'), 'reason')
    number = append(db, None, previous, selected, reason)
    before = latest(db, previous, include_tombstones=True)
    historical = latest(db, selected)
    count = 0
    for entity in sorted(before.keys() | historical.keys()):
        old = before.get(entity)
        target = historical.get(entity)
        body = target['payload'] if target is not None else None
        if old is not None and old['payload'] == body:
            continue
        origin = target['edition'] if target is not None else old['edition']
        write(db, number, entity, old['revision'], body, origin, target['evidence_revision'] if target is not None else None)
        count += 1
    return {'generation': number, 'restored_from': selected, 'applied': count}


def omissions(db, data):
    selected = generation(db, data.get('generation'))
    rows = db.execute('SELECT entity,incoming,current_revision,reason FROM import_omission WHERE generation=? ORDER BY entity', (selected,)).fetchall()
    return {'generation': selected, 'omissions': [dict(row) for row in rows]}


def timeline(db, data):
    entity = intake.identifier(data.get('id'), 'id')
    after = intake.integer(data.get('after', 0), 'after')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT * FROM source_revision WHERE entity=? AND generation>? ORDER BY generation LIMIT ?''',
                      (entity, after, limit + 1)).fetchall()
    events = [{'generation': item['generation'], 'edition': item['edition'], 'revision': item['revision'],
               'withdrawn': item['payload'] is None, 'scope': item['scope']} for item in rows[:limit]]
    return {'id': entity, 'events': events, 'next_after': events[-1]['generation'] if len(rows) > limit else None}


def coverage_by_edition(db, data):
    number = generation(db, data.get('generation'))
    scope = intake.identifier(data.get('scope'), 'scope')
    counts = {}
    current = view(db, number, scope)
    for row in current:
        key = row['edition']
        if key not in counts:
            counts[key] = {'edition': key, 'active_records': 0, 'source': intake.lookup(db, key)['source']}
        counts[key]['active_records'] += 1
    return {'scope': scope, 'generation': number, 'coverage': sorted(counts.values(), key=lambda row: row['edition'])}



def preview(db, data):
    selected = generation(db, data.get('generation'))
    scope = intake.identifier(data.get('scope'), 'scope')
    edition = intake.identifier(data.get('edition'), 'edition')
    intake.lookup(db, edition)
    current = latest(db, selected, include_tombstones=True)
    material = {key: row_to_record(row) for key, row in current.items() if row['scope'] == scope}
    before, expected = semantics.diagnose(list(material.values()))
    fence = []
    candidates = db.execute('SELECT * FROM feed_line WHERE edition=? ORDER BY position', (edition,)).fetchall()
    for entry in candidates:
        entity = entry['entity']
        existing = current.get(entity)
        if existing is not None and existing['revision'] >= entry['revision']:
            fence.append(entity)
            continue
        material.pop(entity, None)
        if entry['payload'] is not None:
            payload = json.loads(entry['payload'])
            if semantics.scope(payload) == scope:
                material[entity] = dict(payload, id=entity, source_revision=entry['revision'], edition=edition)
    examined, findings = semantics.diagnose([material[key] for key in sorted(material)])
    previous = {finding['location'] for finding in expected}
    upcoming = {finding['location'] for finding in findings}
    return {'scope': scope, 'generation': selected, 'edition': edition, 'checked_before': before, 'checked_after': examined,
            'new_locations': sorted(upcoming - previous), 'cleared_locations': sorted(previous - upcoming),
            'remaining_locations': sorted(upcoming & previous), 'revision_filtered_records': fence}
