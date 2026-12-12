import json
from pathlib import Path
import unittest

from service import policy


class ArrivalDisplay(unittest.TestCase):
    def setUp(self):
        data = json.loads((Path(__file__).parents[1] / 'fixtures/inputs.json').read_text())
        self.raw = data['rows']
        self.rows = [policy.validate(row) for row in self.raw[:-1]]
        self.request = policy.query(data['query'])

    def decision(self, **changes):
        return policy.decide(self.rows, self.request | changes)

    def test_same_assignment_for_cluster(self):
        self.assertEqual(self.decision(), self.decision(stop='hill-bottom'))
        self.assertEqual(self.decision()['bucket'], 117)

    def test_holdout_boundary(self):
        self.rows[0].update(exposure=117, countdown=117)
        self.assertEqual(self.decision()['reason'], 'holdout')

    def test_control_boundary(self):
        self.rows[0]['countdown'] = 117
        self.assertEqual(self.decision()['reason'], 'control')

    def test_run_correction_replaces_previous(self):
        self.assertEqual(self.decision()['p90_error_s'], 18)
        self.assertNotIn('run-l', self.decision()['used'])

    def test_error_circuit_reacts_to_revision_removal(self):
        self.rows.pop()
        self.assertEqual(self.decision()['reason'], 'error_circuit_open')

    def test_threshold_is_inclusive(self):
        self.rows[0]['max_error'] = 18
        self.assertEqual(self.decision()['mode'], 'countdown')

    def test_sample_diagnostics_link_quantile_to_record(self):
        data = self.decision()
        self.assertEqual(data['p90_source'], 'run-k')
        self.assertEqual(data['median_error_s'], 9)
        self.assertEqual(data['next_expiry'], 1101)
        self.assertEqual(self.decision(at=data['next_expiry'])['runs'], 2)

    def test_conflicting_exposure_lane(self):
        self.rows.append(policy.validate(self.raw[-1] | {'until': 1070}))
        self.assertEqual(self.decision()['reason'], 'exclusive_display')
        self.assertEqual(self.decision(at=1070)['mode'], 'countdown')

    def test_late_data_is_not_replayed_for_earlier_day(self):
        self.assertEqual(self.decision(at=910)['runs'], 2)
        self.assertEqual(self.decision(at=1150)['reason'], 'insufficient_runs')

    def test_new_version_requires_fresh_sample(self):
        self.rows.append(self.rows[0] | {'version': 5, 'id': 'next'})
        self.assertEqual(self.decision()['runs'], 0)

    def test_same_version_collision_suppresses_experiment(self):
        self.rows.append(self.rows[0] | {'id': 'other'})
        self.assertEqual(self.decision()['reason'], 'ambiguous_assignment')

    def test_empty_lock_rejected(self):
        with self.assertRaises(ValueError):
            policy.validate(self.raw[-1])

    def test_absent_station_fallback(self):
        self.assertEqual(self.decision(stop='elsewhere')['reason'], 'unknown_stop')
        self.assertEqual(self.decision(at=2000)['reason'], 'no_active_trial')
