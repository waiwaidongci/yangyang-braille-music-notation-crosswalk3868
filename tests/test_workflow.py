import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.scenario import load_steps, play


class ReadingRoomWorkflow(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'archive.db'
        self.app = self.reopen()

    def reopen(self):
        return Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def test_workflow_commits_all_but_the_rejected_repair(self):
        steps = load_steps('fixtures/demo.json')
        play(self.app, steps)
        self.assertEqual(len(self.app.recent_actions()), len(steps) - 1)

    def test_restart_preserves_repaired_state(self):
        play(self.app, load_steps('fixtures/demo.json'))
        new = self.reopen()
        actual = new.dispatch('trace-braille-music-symbol', {'scope': 'reading-room-score', 'context': 'pitch', 'source_language': 'en', 'target_language': 'es', 'cells': '⠙'})[0]
        self.assertTrue(new.storage.ready())
        self.assertEqual(actual['generation'], 2)
        self.assertEqual(actual['outcome'], 'musical_symbol_resolved')

    def test_fixture_input_is_valid_and_repeatable(self):
        edition = json.loads(Path('fixtures/reading-room-crosswalk.json').read_text())
        one = self.app.dispatch('stage-music-crosswalk', edition)[0]
        two = self.app.dispatch('stage-music-crosswalk', edition)[0]
        self.assertEqual(one, two)
        self.assertEqual(one['accepted'], len(edition['entries']) - 1)
