import unittest

from service.domain import semantics


def music(identity, **values):
    row = {'scope': 'lessons', 'context': 'pitch', 'language': 'es', 'cells': '⠙',
           'label': 'nota ré', 'music': 'pitch-d', 'table': 'Basic practice 3'}
    return dict(semantics.clean(row | values), id=identity)


class RoundTripTests(unittest.TestCase):
    def query(self, rows, **changes):
        value = {'scope': 'lessons', 'source_language': 'es', 'target_language': 'en', 'cells': '⠙'}
        criteria = semantics.query(value | changes)
        return semantics.search(rows, criteria)

    def test_blank_or_eight_dot_cell_does_not_enter_catalog(self):
        for cells in ('⠀', '⣀'):
            with self.subTest(cells=cells), self.assertRaises(ValueError):
                music('nonstandard', cells=cells)

    def test_localized_accents_fold_for_word_search(self):
        self.assertEqual(semantics.label('NOTA ré'), 'nota re')

    def test_same_symbol_in_distinct_contexts_has_distinct_semantics(self):
        rows = [music('pitched'), music('duration', label='negra', context='duration', music='quarter')]
        self.assertEqual(semantics.diagnose(rows), (4, []))
        self.assertEqual(self.query(rows)['outcome'], 'score_context_needed')

    def test_collision_is_localized_to_language_context_and_direction(self):
        rows = [music('one'), music('two', label='nota mi', music='pitch-e')]
        _, issues = semantics.diagnose(rows)
        self.assertEqual([item['location'] for item in issues], ['es/pitch/cells/⠙'])

    def test_known_source_missing_target_degrades(self):
        self.assertEqual(self.query([music('one')], context='pitch')['outcome'], 'translation_table_incomplete')

    def test_lossless_cross_language_search_preserves_target_sources(self):
        rows = [music('source'), music('target', label='letter d', language='en')]
        report = self.query(rows, context='pitch')
        self.assertEqual(report['outcome'], 'musical_symbol_resolved')
        self.assertEqual([item['id'] for item in report['matches']], ['target'])
