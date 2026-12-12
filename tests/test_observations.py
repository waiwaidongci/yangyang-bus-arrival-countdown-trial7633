from service.domain import observations
from service.errors import ServiceError
from tests import DomainTestCase


class ObservationTests(DomainTestCase):
    def test_empty_coverage_has_unknown_rate(self):
        report = self.call("coverage")
        self.assertEqual(report["overall"]["total"], 0)
        self.assertIsNone(report["overall"]["ready_rate"])
        self.assertIsNone(report["overall"]["average_used_size"])

    def test_initial_lookup_count_survives_release(self):
        self.run_lookup()
        self.open_initial()
        self.run_lookup()
        report = self.call("coverage")
        self.assertEqual([row["generation"] for row in report["by_generation"]], [0, 1])
        self.assertEqual(report["overall"]["statuses"]["empty_release"], 1)
        self.assertEqual(report["overall"]["total"], 2)

    def test_gate_history_splits_observation_epochs(self):
        self.open_initial()
        self.run_lookup()
        self.exclude()
        self.run_lookup()
        report = self.call("coverage")
        self.assertEqual(report["overall"]["gate_epochs"], [{"epoch": 0, "total": 1}, {"epoch": 1, "total": 1}])
        trace = self.call("trace-lookups", self.query_body)
        self.assertEqual([row["version_changed"] for row in trace["observations"]], [False, True])
        self.assertGreater(trace["result_variants"], 1)

    def test_comparison_pairs_at_most_once_under_same_epoch(self):
        self.open_initial()
        self.run_lookup()
        self.run_lookup()
        self.withdraw(self.target)
        self.run_lookup()
        report = self.call("compare-coverage", {"baseline": 1, "candidate": 2})
        self.assertEqual(report["paired"], 1)
        self.assertEqual(report["changed"], 1)
        self.assertEqual(report["change_rate"], 1)

    def test_comparison_excludes_incompatible_gate_epochs(self):
        self.open_initial()
        self.run_lookup()
        self.exclude()
        self.withdraw(self.target)
        self.run_lookup()
        report = self.call("compare-coverage", {"baseline": 1, "candidate": 2})
        self.assertEqual((report["paired"], report["unpaired_baseline"], report["unpaired_candidate"]), (0, 1, 1))
        self.assertIsNone(report["change_rate"])

    def test_window_bounds_and_exclusive_cursor(self):
        self.open_initial()
        self.run_lookup()
        self.run_lookup()
        page = self.call("coverage", {"window": 1})
        old = self.call("coverage", {"window": 1, "before_sequence": page["before_sequence"]})
        self.assertLess(old["before_sequence"], page["before_sequence"])
        with self.assertRaises(ServiceError):
            self.call("coverage", {"window": observations.MAX_WINDOW + 1})
