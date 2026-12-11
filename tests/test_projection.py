import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import projection, workflow
from service.errors import ServiceError


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'projection.db', workflow.configure, workflow.ACTIONS)
        self.sample = json.loads(Path('fixtures/reading-room-crosswalk.json').read_text())
        self.id = self.sample['entries'][0]['id']
        self.put(self.sample['edition'], self.sample['entries'], 0)

    def put(self, name, items, expected):
        self.app.dispatch('stage-music-crosswalk', {'edition': name, 'source': 'test intake source', 'entries': items})
        return self.app.dispatch('publish-music-notation', {'edition': name, 'expected_generation': expected})[0]

    def test_removed_record_does_not_erase_historical_evidence(self):
        self.put('amendment', [{'id': self.id, 'revision': 2, 'operation': 'withdraw'}], 1)
        with self.app.storage.connection() as db:
            self.assertEqual(len(projection.view(db, 1)), len(self.sample['entries']) - 1)
            self.assertEqual(len(projection.view(db, 2)), len(self.sample['entries']) - 2)
            history = projection.timeline(db, {'id': self.id})
        self.assertTrue(history['events'][-1]['withdrawn'])

    def test_late_row_does_not_resurrect_after_withdrawal(self):
        self.put('amendment', [{'id': self.id, 'revision': 2, 'operation': 'withdraw'}], 1)
        accepted = self.put('late', [self.sample['entries'][0]], 2)
        self.assertEqual(accepted['applied'], 0)
        with self.app.storage.connection() as db:
            row = projection.omissions(db, {'generation': 3})['omissions'][0]
            self.assertEqual(row['reason'], 'revision_fence')
            self.assertTrue(all(item['id'] != self.id for item in projection.view(db, 3)))

    def test_stale_publisher_cannot_override_active_generation(self):
        with self.assertRaises(ServiceError) as caught:
            self.put('late-publisher', [self.sample['entries'][0]], 0)
        self.assertEqual(caught.exception.code, 'head_moved')
        with self.app.storage.connection() as db:
            self.assertEqual(projection.head(db), 1)

    def test_replayed_row_has_no_duplicate_active_projection(self):
        actual = self.put('same-record', [self.sample['entries'][0]], 1)
        self.assertEqual(actual['ignored'], 1)
        with self.app.storage.connection() as db:
            self.assertEqual(projection.omissions(db, {'generation': 2})['omissions'][0]['reason'], 'duplicate_revision')
            self.assertEqual(len(projection.view(db, 2)), len(self.sample['entries']) - 1)

    def test_restore_prior_generation_preserves_revision_fence(self):
        self.put('amendment', [{'id': self.id, 'revision': 3, 'operation': 'withdraw'}], 1)
        response = self.app.dispatch('restore-publication', {'expected_generation': 2, 'generation': 1, 'reason': 'source restored'})[0]
        self.assertEqual(response['generation'], 3)
        late = self.put('late', [dict(self.sample['entries'][0], revision=2)], 3)
        self.assertEqual(late['ignored'], 1)
        with self.app.storage.connection() as db:
            self.assertEqual(projection.view(db, 1), projection.view(db, 4))

    def test_edition_coverage_preserves_origin_after_head_moves(self):
        self.put('counter-check', [self.sample['entries'][0]], 1)
        with self.app.storage.connection() as db:
            report = projection.coverage_by_edition(db, {'scope': {'scope': 'reading-room-score', 'context': 'pitch', 'source_language': 'en', 'target_language': 'es', 'cells': '⠙'}['scope']})
        self.assertEqual(report['coverage'][0]['active_records'], len(self.sample['entries']) - 1)
        self.assertEqual(report['coverage'][0]['edition'], self.sample['edition'])
