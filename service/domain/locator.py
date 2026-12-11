"""Serve contextual lookups and preserve the evidence seen by reading-room operators."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import intake, projection, semantics, verify


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reading_trace(
        trace TEXT PRIMARY KEY, generation INTEGER NOT NULL,
        scope TEXT NOT NULL, raw_request TEXT NOT NULL, result TEXT NOT NULL,
        digest TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS trace_review(
        trace TEXT NOT NULL REFERENCES reading_trace(trace), sequence INTEGER NOT NULL,
        generation INTEGER NOT NULL, examiner TEXT NOT NULL, note TEXT NOT NULL,
        details TEXT NOT NULL, PRIMARY KEY(trace,sequence)
    ) WITHOUT ROWID''')


def search(db, data, snapshot=None):
    prepared = semantics.query(data)
    scope = semantics.scope(prepared)
    number = projection.generation(db, data.get('generation')) if snapshot is None else snapshot
    evidence = projection.view(db, number, scope)
    response = semantics.search(evidence, prepared)
    limit = intake.integer(data.get('limit', 12), 'limit', 1, 30)
    match_count = len(response['matches'])
    response['matches'] = response['matches'][:limit]
    response['match_ids'] = [item['id'] for item in response['matches']]
    return {'generation': number, 'scope': scope, 'match_count': match_count, **response}


def digest(response):
    return payload_hash({key: value for key, value in response.items() if key != 'generation'})


def keep(db, data):
    trace = intake.identifier(data.get('trace'), 'trace')
    query = data.get('query')
    if not isinstance(query, dict) or 'generation' in query:
        raise ValueError('trace requires a query against the current publication')
    existing = db.execute('SELECT raw_request,result FROM reading_trace WHERE trace=?', (trace,)).fetchone()
    if existing:
        if json.loads(existing['raw_request']) != query:
            raise ServiceError(409, 'trace_conflict', 'Reading trace already records another inquiry')
        original = json.loads(existing['result'])
        return {'trace': trace, 'generation': original['generation'], 'outcome': original['outcome'], 'created': False}
    output = search(db, query)
    if output['generation'] == 0:
        raise ServiceError(409, 'no_publication', 'No source generation has been published')
    db.execute('INSERT INTO reading_trace(trace,generation,scope,raw_request,result,digest) VALUES(?,?,?,?,?,?)',
               (trace, output['generation'], output['scope'], encode(query), encode(output), digest(output)))
    return {'trace': trace, 'generation': output['generation'], 'outcome': output['outcome'], 'created': True}


def require_trace(db, data):
    trace = intake.identifier(data.get('trace'), 'trace')
    row = db.execute('SELECT * FROM reading_trace WHERE trace=?', (trace,)).fetchone()
    if row is None:
        raise ServiceError(404, 'trace_missing', 'Reading trace was not found')
    return row


def diff(old, updated):
    first = {item['id']: payload_hash(item) for item in old['matches']}
    second = {item['id']: payload_hash(item) for item in updated['matches']}
    return {'added': sorted(second.keys() - first.keys()), 'removed': sorted(first.keys() - second.keys()),
            'revised': sorted(key for key in first.keys() & second.keys() if first[key] != second[key])}


def replay(db, data):
    trace = require_trace(db, data)
    old = json.loads(trace['result'])
    new = search(db, json.loads(trace['raw_request']))
    return {'trace': trace['trace'], 'prior_generation': old['generation'], 'generation': new['generation'],
            'prior_outcome': old['outcome'], 'outcome': new['outcome'], 'comparison': diff(old, new),
            'changed': trace['digest'] != digest(new)}


def review(db, data):
    row = require_trace(db, data)
    expected = intake.integer(data.get('expected_generation'), 'expected_generation', 1)
    examiner = intake.identifier(data.get('examiner'), 'examiner')
    note = intake.text(data.get('note'), 'note', 300)
    if expected != projection.head(db):
        raise ServiceError(409, 'review_stale', 'Read the current generation before reviewing the trace')
    confirmation = verify.inspect(db, {'report': data.get('report')})
    if confirmation['generation'] != expected or confirmation['scope'] != row['scope']:
        raise ServiceError(409, 'review_report_mismatch', 'The provided report covers a different scope or generation')
    details = replay(db, data)
    sequence = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM trace_review WHERE trace=?', (row['trace'],)).fetchone()[0]
    db.execute('INSERT INTO trace_review VALUES(?,?,?,?,?,?)', (row['trace'], sequence, expected, examiner, note, encode(details)))
    return dict(details, review_sequence=sequence, examiner=examiner, report=confirmation['id'])


def trace_details(db, data):
    trace = require_trace(db, data)
    after = intake.integer(data.get('after', 0), 'after')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT sequence,generation,examiner,note,details FROM trace_review
        WHERE trace=? AND sequence>? ORDER BY sequence LIMIT ?''', (trace['trace'], after, limit + 1)).fetchall()
    reviews = [dict(row, details=json.loads(row['details'])) for row in rows[:limit]]
    return {'trace': trace['trace'], 'query': json.loads(trace['raw_request']), 'original': json.loads(trace['result']),
            'reviews': reviews, 'next_after': reviews[-1]['sequence'] if len(rows) > limit else None}


def browse(db, data):
    number = projection.generation(db, data.get('generation'))
    scope = intake.identifier(data.get('scope'), 'scope')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    after = data.get('after', '')
    if after:
        intake.identifier(after, 'after')
    entries = [item for item in projection.view(db, number, scope) if item['id'] > after]
    return {'scope': scope, 'generation': number, 'records': entries[:limit],
            'next_after': entries[limit - 1]['id'] if len(entries) > limit else None}


def lookup_window(db, data):
    request = data.get('query')
    if not isinstance(request, dict) or 'generation' in request:
        raise ValueError('query must be an object without a generation override')
    left = projection.generation(db, intake.integer(data.get('from_generation'), 'from_generation', 1))
    right = projection.generation(db, data.get('to_generation'))
    if left > right:
        raise ValueError('from_generation must not be later than to_generation')
    before = search(db, request, snapshot=left)
    after = search(db, request, snapshot=right)
    return {'scope': before['scope'], 'from_generation': left, 'to_generation': right,
            'before_outcome': before['outcome'], 'after_outcome': after['outcome'], **diff(before, after)}


def open_traces(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    before = data.get('before')
    if before is not None:
        intake.identifier(before, 'before')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    head = projection.head(db)
    rows = db.execute('''SELECT t.trace,t.generation,t.digest,t.created_at FROM reading_trace AS t
        WHERE t.scope=? AND (? IS NULL OR t.trace<?) AND NOT EXISTS(
            SELECT 1 FROM trace_review AS r WHERE r.trace=t.trace AND r.generation=?
        ) ORDER BY t.trace DESC LIMIT ?''', (scope, before, before, head, limit + 1)).fetchall()
    selected = [dict(row, stale=row['generation'] != head) for row in rows[:limit]]
    return {'scope': scope, 'generation': head, 'traces': selected,
            'next_before': selected[-1]['trace'] if len(rows) > limit else None}
