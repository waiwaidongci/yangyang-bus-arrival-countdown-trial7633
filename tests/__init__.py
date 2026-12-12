"""Resource paths shared by both test discovery runners."""
from pathlib import Path

FIXTURE_DIRECTORY = Path(__file__).resolve().parents[1] / 'fixtures'

import json
from tempfile import TemporaryDirectory
from unittest import TestCase


class DomainTestCase(TestCase):
    def setUp(self):
        from service.application import Application
        from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "workflow.db", configure, ACTIONS, REPLAY_ACTIONS)
        self.input = json.loads((FIXTURE_DIRECTORY / "inputs.json").read_text())
        self.sample = self.input["rows"]
        self.query_body = {"query": self.input["query"]}
        self.target = self.input["blocked"]
        self.first = self.staged((self.target,))[0]

    def staged(self, identifiers):
        from service.domain.intake import change_for

        rows = [row for row in self.sample if isinstance(row, dict) and row.get("id") in identifiers]
        return [row for row in rows if change_for(row).document is not None]

    def call(self, action, body=None):
        return self.app.dispatch(action, body if body is not None else {})[0]

    def open_initial(self):
        self.call("stage-rows", {"draft": "initial", "rows": self.sample})
        return self.call("publish", {"draft": "initial", "expected_generation": 0})

    def withdraw(self, identifier, generation=1):
        self.call("stage-rows", {"draft": f"drop-{generation}", "rows": [{"id": identifier, "op": "withdraw"}]})
        return self.call("publish", {"draft": f"drop-{generation}", "expected_generation": generation})

    def exclude(self, expected=0):
        return self.call("exclude", {"id": self.target, "reason": "pending source review", "expected_epoch": expected})

    def run_lookup(self, **fields):
        from service.domain.workflow import PRIMARY

        return self.call(PRIMARY, self.query_body | fields)
