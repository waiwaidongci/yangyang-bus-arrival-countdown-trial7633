import json
from pathlib import Path
import unittest

from service import rotation
from tests import FIXTURE_DIRECTORY


class RotationPlanner(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((FIXTURE_DIRECTORY / "rotation.json").read_text())
        self.plan = rotation.plan(self.config)

    def test_three_groups_per_round_and_two_rounds_per_group(self):
        rounds = self.plan["rounds"]
        self.assertTrue(all(len(slate) == 3 for slate in rounds))
        for group in self.plan["clusters"]:
            self.assertEqual(sum(group in slate for slate in rounds), 2)

    def test_reported_counts_are_pareto_optimal(self):
        self.assertEqual((self.plan["benefit"], self.plan["worst_case"]), (140, 120))
        config = rotation.normalize(self.config)
        chosen = (self.plan["benefit"], self.plan["worst_case"])
        for arrangement in rotation._arrangements(config):
            candidate = rotation._score(arrangement, config)
            if candidate[0] >= chosen[0] and candidate[1] >= chosen[1]:
                self.assertEqual(candidate, chosen, "a dominating arrangement exists")

    def test_moment_two_and_three_use_the_pausable_groups(self):
        self.assertEqual(self.plan["rounds"][1], ["A", "B", "C"])
        self.assertEqual(self.plan["rounds"][2], ["D", "E", "F"])

    def test_scenarios_cover_every_pause_combination(self):
        self.assertEqual(len(self.plan["scenarios"]), 16)
        worst = min(scenario["benefit"] for scenario in self.plan["scenarios"])
        self.assertEqual(worst, self.plan["worst_case"])

    def test_pause_only_removes_the_named_group(self):
        shown, info = rotation.resolve(self.plan, 2, "D", {"E"})
        self.assertTrue(shown)
        self.assertEqual(info["round"], ["D", "F"])
        shown, info = rotation.resolve(self.plan, 2, "E", {"E"})
        self.assertFalse(shown)
        self.assertTrue(info["dropped"])

    def test_rounds_are_identical_for_the_same_messages(self):
        first = rotation.plan(json.loads((FIXTURE_DIRECTORY / "rotation.json").read_text()))
        self.assertEqual(first["rounds"], self.plan["rounds"])

    def test_moment_window_is_half_open(self):
        self.assertEqual(rotation.moment_index(self.plan, 1009), 0)
        self.assertEqual(rotation.moment_index(self.plan, 1010), 1)
        self.assertIsNone(rotation.moment_index(self.plan, 1040))
        self.assertIsNone(rotation.moment_index(self.plan, 999))

    def test_invalid_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            rotation.normalize({**self.config, "pauses": [[], ["A", "B"], [], []]})
        with self.assertRaises(ValueError):
            rotation.normalize({**self.config, "moments": [1010, 1000, 1020, 1030]})
        with self.assertRaises(ValueError):
            rotation.normalize({**self.config, "transfers": [[{"AA": 1}], [], [], []]})
