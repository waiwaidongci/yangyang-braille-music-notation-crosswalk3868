import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import intake, workflow
from service.errors import ServiceError


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'delivery.db', workflow.configure, workflow.ACTIONS)
        self.sample = json.loads(Path('fixtures/reading-room-crosswalk.json').read_text())

    def deliver(self, document):
        return self.app.dispatch('stage-music-crosswalk', document)[0]

    def test_replaying_a_frozen_delivery_keeps_a_single_row(self):
        response = self.deliver(self.sample)
        self.assertEqual(response, self.deliver(self.sample))
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM feed_delivery').fetchone()[0], 1)

    def test_an_existing_edition_cannot_be_changed(self):
        self.deliver(self.sample)
        with self.assertRaises(ServiceError) as caught:
            self.deliver(dict(self.sample, source='another upstream source'))
        self.assertEqual(caught.exception.code, 'edition_conflict')

    def test_quarantine_retains_position_but_good_rows_remain_available(self):
        self.deliver(self.sample)
        edition = self.sample['edition']
        with self.app.storage.connection() as db:
            report = intake.rejection_report(db, {'edition': edition})
            evidence = intake.line_at(db, {'edition': edition, 'position': 1})
        self.assertEqual(report['rejections'][0]['position'], len(self.sample['entries']))
        self.assertEqual(evidence['id'], self.sample['entries'][0]['id'])

    def test_duplicate_source_line_does_not_replace_the_first(self):
        row = self.sample['entries'][0]
        response = self.deliver(dict(self.sample, entries=[row, dict(row, revision=row['revision'] + 1)]))
        self.assertEqual((response['accepted'], response['rejected']), (1, 1))
        with self.app.storage.connection() as db:
            self.assertEqual(intake.rejection_report(db, {'edition': response['edition']})['rejections'][0]['reason'], 'duplicate_source_id')

    def test_date_and_revision_validation_do_not_guess(self):
        with self.assertRaises(ValueError):
            intake.calendar('1967-02-29', 'day')
        with self.assertRaises(ValueError):
            intake.integer(True, 'revision')

    def test_source_manifest_tracks_deletions_separately(self):
        self.deliver(dict(self.sample, entries=[self.sample['entries'][0], {'id': 'absent', 'revision': 4, 'operation': 'withdraw'}]))
        with self.app.storage.connection() as db:
            manifest = intake.manifest(db, {'edition': self.sample['edition']})
        self.assertEqual(manifest['withdrawals'], [{'id': 'absent', 'revision': 4}])
        self.assertEqual(sum(manifest['scopes'].values()), 1)
