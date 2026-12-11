"""Resolve Braille music token crosswalks without losing notation context."""
from collections import defaultdict
import re
import unicodedata

INVARIANT = 'localized_music_notation_round_trips_by_context'
CONTEXTS = ('pitch', 'duration', 'rest', 'accent')
LANGUAGES = ('en', 'es', 'fr')


def scope(data):
    return data['scope']


def token(value):
    from .intake import text
    cell = text(value, 'braille token', 10)
    if not 1 <= len(cell) <= 4 or not all(0x2801 <= ord(ch) <= 0x283f for ch in cell):
        raise ValueError('braille token must contain 1–4 nonblank six-dot cells')
    return cell


def label(value):
    from .intake import text
    decomposed = unicodedata.normalize('NFKD', text(value, 'local notation', 28).casefold())
    result = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    if not re.fullmatch(r'[^\W_]+(?:[- ][^\W_]+){0,3}', result):
        raise ValueError('local notation must be a compact music label')
    return result.replace('-', ' ')


def language(value):
    if value not in LANGUAGES:
        raise ValueError('language must be en, es or fr')
    return value


def clean(raw):
    from .intake import identifier, text
    context = raw.get('context')
    if context not in CONTEXTS:
        raise ValueError('unknown score context')
    return {'scope': identifier(raw.get('scope'), 'notation edition'), 'context': context,
            'language': language(raw.get('language')), 'cells': token(raw.get('cells')),
            'label': label(raw.get('label')), 'music': identifier(raw.get('music'), 'semantic key'),
            'table': text(raw.get('table'), 'source table')}


def query(data):
    from .intake import identifier
    context = data.get('context')
    if context not in (None, *CONTEXTS):
        raise ValueError('unknown score context')
    cells = data.get('cells')
    words = data.get('label')
    if (cells is None) == (words is None):
        raise ValueError('supply exactly one Braille token or music label')
    return {'scope': identifier(data.get('scope'), 'notation edition'), 'context': context,
            'source': language(data.get('source_language')), 'target': language(data.get('target_language')),
            'key': 'cells' if cells is not None else 'label', 'value': token(cells) if cells is not None else label(words)}


def reverse_index(rows, key):
    selected = defaultdict(list)
    for row in rows:
        selected[row['language'], row['context'], row[key]].append(row)
    return selected


def search(rows, q):
    source = [row for row in rows if row['language'] == q['source'] and (q['context'] is None or row['context'] == q['context'])
              and row[q['key']] == q['value']]
    semantic = {(row['context'], row['music']) for row in source}
    target = [row for row in rows if row['language'] == q['target'] and (row['context'], row['music']) in semantic]
    target_meanings = {(row['context'], row['music']) for row in target}
    labels = reverse_index(rows, 'label')
    cells = reverse_index(rows, 'cells')
    collisions = []
    for row in [*source, *target]:
        linked = labels[row['language'], row['context'], row['label']] + cells[row['language'], row['context'], row['cells']]
        if any(other['music'] != row['music'] for other in linked):
            collisions.append(row['id'])
    if not source:
        outcome = 'music_token_unknown'
    elif len({context for context, _ in semantic}) > 1:
        outcome = 'score_context_needed'
    elif len(semantic) > 1 or collisions:
        outcome = 'notation_round_trip_loss'
    elif target_meanings != semantic:
        outcome = 'translation_table_incomplete'
    else:
        outcome = 'musical_symbol_resolved'
    return {'outcome': outcome, 'matches': target, 'source_ids': [row['id'] for row in source],
            'conflicted_symbols': sorted(set(collisions))}


def diagnose(rows):
    issues, checked = [], 0
    for column in ('cells', 'label'):
        for (language_code, context, value), nodes in sorted(reverse_index(rows, column).items()):
            checked += 1
            keys = sorted({row['music'] for row in nodes})
            if len(keys) > 1:
                issues.append({'location': f'{language_code}/{context}/{column}/{value}', 'language': language_code,
                               'context': context, 'key_kind': column, 'symbol': value, 'meanings': keys,
                               'ids': [row['id'] for row in nodes], 'tables': sorted({row['table'] for row in nodes}),
                               'suspected_cause': 'semantic_collision_in_reverse_table'})
    return checked, issues


def symbol_controls(db, data):
    from .projection import generation, view
    q = query(data)
    version = generation(db, data.get('generation'))
    rows = view(db, version, q['scope'])
    readings = []
    for context in CONTEXTS:
        report = search(rows, dict(q, context=context))
        readings.append({'context': context, 'outcome': report['outcome'], 'candidate_count': len(report['matches'])})
    return {'generation': version, 'scope': q['scope'], 'contexts': readings}


def localized_score_line(db, data):
    from .projection import generation, view
    from .intake import identifier
    rows = data.get('symbols')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 24:
        raise ValueError('symbols must contain 1–24 localized tokens')
    scope_name = identifier(data.get('scope'), 'notation edition')
    source = language(data.get('source_language'))
    target = language(data.get('target_language'))
    version = generation(db, data.get('generation'))
    references = view(db, version, scope_name)
    notation = []
    for slot, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError('each symbol must be an object')
        requested = query(dict(row, scope=scope_name, source_language=source, target_language=target))
        results = search(references, requested)
        notation.append({'position': slot, 'outcome': results['outcome'],
                         'localized_labels': sorted({item['label'] for item in results['matches']}),
                         'sources': results['source_ids']})
    return {'generation': version, 'target_language': target, 'symbols': notation,
            'ready': all(item['outcome'] == 'musical_symbol_resolved' for item in notation)}
