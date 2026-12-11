from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import verify, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play


class IntegrityReports(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'report.db', workflow.configure, workflow.ACTIONS)
        self.steps = load_steps('fixtures/demo.json')
        self.scope = {'scope': 'reading-room-score', 'context': 'pitch', 'source_language': 'en', 'target_language': 'es', 'cells': '⠙'}['scope']

    def test_empty_scope_is_distinct_from_a_clear_scope(self):
        observed = self.app.dispatch('check-notation-round-trips', {'scope': self.scope})[0]
        self.assertEqual((observed['status'], observed['checked']), ('empty', 0))

    def test_finding_is_computed_and_not_accepted_as_input(self):
        play(self.app, self.steps[:3])
        original = self.app.dispatch('check-notation-round-trips', {'scope': self.scope, 'violations': 0})[0]
        without_hint = self.app.dispatch('check-notation-round-trips', {'scope': self.scope})[0]
        self.assertEqual(original, without_hint)
        self.assertEqual(without_hint['violations'], 1)
        self.assertIn('suspected_cause', without_hint['issues'][0])

    def test_unresolved_current_report_keeps_repair_case_open(self):
        play(self.app, self.steps[:7])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('resolve-repair-case', {'case': 'source-correction', 'report': 1, 'resolution': 'unchecked'})
        self.assertEqual(caught.exception.code, 'wrong_repair_report')

    def test_compare_keeps_a_stable_identity_for_resolved_bound(self):
        play(self.app, self.steps)
        with self.app.storage.connection() as db:
            initial = verify.inspect(db, {'report': 1})
            diff = verify.compare(db, {'before': 1, 'after': 2})
        self.assertEqual(diff['resolved'], [initial['issues'][0]['location']])
        self.assertEqual(diff['new'], [])

    def test_historical_findings_are_not_current_after_recovery(self):
        play(self.app, self.steps)
        with self.app.storage.connection() as db:
            recurring = verify.recurring_issues(db, {'scope': self.scope})
            self.assertEqual(recurring['report_count'], 2)
            self.assertFalse(recurring['observations'][0]['unresolved'])

    def test_repair_closure_is_idempotent_after_restart(self):
        play(self.app, self.steps)
        request = self.steps[-2].data
        self.assertEqual(self.app.dispatch('resolve-repair-case', request)[0]['status'], 'resolved')
        with self.assertRaises(ServiceError):
            self.app.dispatch('resolve-repair-case', request | {'resolution': 'replace it'})
