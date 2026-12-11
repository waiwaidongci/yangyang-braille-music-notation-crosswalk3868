"""Compute coverage checks from the durable read model and compare successive reports."""
from dataclasses import dataclass
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import intake, projection, semantics


@dataclass(frozen=True)
class Check:
    rule: str
    checked: int
    issues: list

    def summary(self):
        problem_count = len(self.issues)
        return {'rule': self.rule, 'status': 'degraded' if problem_count else ('clear' if self.checked else 'empty'),
                'checked': self.checked, 'violations': problem_count, 'issues': self.issues}


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS integrity_report(
        id INTEGER PRIMARY KEY, generation INTEGER NOT NULL,
        scope TEXT NOT NULL, rule TEXT NOT NULL, status TEXT NOT NULL,
        checked INTEGER NOT NULL, issues TEXT NOT NULL, digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(generation,scope,rule)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS repair_case(
        case_id TEXT PRIMARY KEY, report_id INTEGER NOT NULL REFERENCES integrity_report(id),
        owner TEXT NOT NULL, note TEXT NOT NULL, opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        closed_report INTEGER REFERENCES integrity_report(id), resolution TEXT
    ) WITHOUT ROWID''')


def run(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    generation = projection.generation(db, data.get('generation'))
    inputs = projection.view(db, generation, scope)
    checked, findings = semantics.diagnose(inputs)
    locations = [item['location'] for item in findings]
    if len(locations) != len(set(locations)):
        raise RuntimeError('Diagnostics emitted multiple identities for the same scope window')
    result = Check(semantics.INVARIANT, checked, findings).summary()
    digest = payload_hash(result)
    db.execute('''INSERT OR IGNORE INTO integrity_report(generation,scope,rule,status,checked,issues,digest)
        VALUES(?,?,?,?,?,?,?)''', (generation, scope, result['rule'], result['status'], checked, encode(findings), digest))
    report = db.execute('SELECT id,digest FROM integrity_report WHERE generation=? AND scope=? AND rule=?',
                        (generation, scope, result['rule'])).fetchone()
    if report['digest'] != digest:
        raise ServiceError(409, 'integrity_definition_changed', 'This check needs a new rule identifier after changing its logic')
    return dict(result, scope=scope, generation=generation, report=report['id'], fingerprint=digest)


def read(db, identity):
    identity = intake.integer(identity, 'report', 1)
    report = db.execute('SELECT * FROM integrity_report WHERE id=?', (identity,)).fetchone()
    if report is None:
        raise ServiceError(404, 'report_missing', 'Integrity report was not found')
    return report


def inspect(db, data):
    report = read(db, data.get('report'))
    return dict(report, issues=json.loads(report['issues']))


def compare(db, data):
    initial = read(db, data.get('before'))
    current = read(db, data.get('after'))
    if (initial['scope'], initial['rule']) != (current['scope'], current['rule']) or initial['generation'] > current['generation']:
        raise ValueError('reports must share a scope and rule, ordered by generation')
    one = {issue['location']: issue for issue in json.loads(initial['issues'])}
    two = {issue['location']: issue for issue in json.loads(current['issues'])}
    return {'before': initial['id'], 'after': current['id'], 'resolved': sorted(one.keys() - two.keys()),
            'new': sorted(two.keys() - one.keys()), 'persisting': sorted(one.keys() & two.keys()),
            'modified': sorted(key for key in one.keys() & two.keys() if one[key] != two[key])}


def open_case(db, data):
    identifier = intake.identifier(data.get('case'), 'case')
    owner = intake.identifier(data.get('owner'), 'owner')
    note = intake.text(data.get('note'), 'note', 300)
    report = read(db, data.get('report'))
    if report['status'] != 'degraded':
        raise ServiceError(409, 'no_issue_present', 'A repair case needs a report with observed violations')
    former = db.execute('SELECT report_id,owner,note FROM repair_case WHERE case_id=?', (identifier,)).fetchone()
    if former and tuple(former) != (report['id'], owner, note):
        raise ServiceError(409, 'case_conflict', 'This case already references other findings')
    db.execute('INSERT OR IGNORE INTO repair_case(case_id,report_id,owner,note) VALUES(?,?,?,?)',
               (identifier, report['id'], owner, note))
    return {'case': identifier, 'owner': owner, 'report': report['id'], 'created': former is None}


def finish_case(db, data):
    identifier = intake.identifier(data.get('case'), 'case')
    reason = intake.text(data.get('resolution'), 'resolution', 300)
    case = db.execute('SELECT * FROM repair_case WHERE case_id=?', (identifier,)).fetchone()
    if case is None:
        raise ServiceError(404, 'case_missing', 'Repair case was not found')
    new = read(db, data.get('report'))
    old = read(db, case['report_id'])
    if case['closed_report'] is not None:
        if (case['closed_report'], case['resolution']) == (new['id'], reason):
            return {'case': identifier, 'status': 'resolved', 'report': new['id']}
        raise ServiceError(409, 'case_closed', 'Repair case already has a different resolution')
    if (new['scope'], new['rule']) != (old['scope'], old['rule']) or new['generation'] <= old['generation']:
        raise ServiceError(409, 'wrong_repair_report', 'Choose a subsequent report for the same scope and check')
    if new['status'] != 'clear' or new['generation'] != projection.head(db):
        raise ServiceError(409, 'repair_unverified', 'Check the current publication and clear remaining findings')
    db.execute('UPDATE repair_case SET closed_report=?,resolution=? WHERE case_id=?', (new['id'], reason, identifier))
    return {'case': identifier, 'status': 'resolved', 'report': new['id']}


def listings(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    after = intake.integer(data.get('after', 0), 'after')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT id,generation,rule,status,checked,digest FROM integrity_report
        WHERE scope=? AND id>? ORDER BY id LIMIT ?''', (scope, after, limit + 1)).fetchall()
    return {'scope': scope, 'reports': [dict(row) for row in rows[:limit]],
            'next_after': rows[limit - 1]['id'] if len(rows) > limit else None}


def recurring_issues(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    before = intake.integer(data.get('before', intake.MAX_REV), 'before', 1)
    span = intake.integer(data.get('limit', 12), 'limit', 2, 50)
    rows = db.execute('''SELECT id,generation,status,issues FROM integrity_report
        WHERE scope=? AND rule=? AND id<? ORDER BY generation DESC,id DESC LIMIT ?''', (scope, semantics.INVARIANT, before, span)).fetchall()
    track = {}
    for row in reversed(rows):
        for issue in json.loads(row['issues']):
            location = issue['location']
            if location not in track:
                track[location] = {'location': location, 'first_generation': row['generation'], 'occurrences': 0}
            seen = track[location]
            seen['last_generation'] = row['generation']
            seen['occurrences'] += 1
    active_generation = rows[0]['generation'] if rows else None
    output = [dict(item, unresolved=item['last_generation'] == active_generation) for item in track.values()]
    output.sort(key=lambda item: (-item['occurrences'], item['location']))
    return {'scope': scope, 'report_count': len(rows), 'observations': output, 'latest_generation': active_generation}
