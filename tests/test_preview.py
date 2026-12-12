from service.domain import preview
from service.errors import ServiceError
from tests import DomainTestCase


class ReleasePreviewTests(DomainTestCase):
    def setUp(self):
        super().setUp()
        self.open_initial()
        self.call('stage-rows', {'draft': 'correction', 'rows': [{'id': self.target, 'op': 'withdraw'}]})
        self.launch = {'expected_generation': 1, 'draft': 'correction', 'review': 'review-1'}
        self.preview = self.launch | {'queries': [self.input['query']], 'expected_epoch': 0}

    def test_simulation_rolls_back_without_recording_a_live_query(self):
        before = self.call('status')
        outcome = self.call('trial-release', self.preview)
        self.assertEqual(outcome['impacts'], 1)
        self.assertFalse(outcome['permitted'])
        self.assertEqual(self.call('coverage')['overall']['total'], 0)
        self.assertEqual(self.call('status'), before)
        self.assertIsNone(self.call('inspect-draft', self.launch)['published_generation'])

    def test_repeated_probe_cannot_dilute_impacts(self):
        with self.assertRaisesRegex(ValueError, 'Repeated'):
            preview.probes_for({'queries': [self.input['query'], self.input['query']]})

    def test_denied_review_cannot_be_omitted(self):
        self.call('trial-release', self.preview)
        for review, error in [('review-1', 'impact_budget'), (None, 'review_required')]:
            with self.assertRaises(ServiceError) as rejected:
                self.call('publish', self.launch | {'review': review})
            self.assertEqual(rejected.exception.code, error)
        self.assertEqual(self.call('status')['release']['generation'], 1)

    def test_visible_equivalence_permits_reviewed_release_once(self):
        self.exclude()
        checked = self.call('trial-release', self.preview | {'expected_epoch': 1})
        self.assertEqual(checked['transitions'], {'stable': 1})
        self.assertTrue(checked['permitted'])
        self.assertEqual(self.call('publish', self.launch)['generation'], 2)
        self.assertEqual(self.call('review-impact', self.launch)['committed'], 2)
        with self.assertRaises(ServiceError):
            self.call('publish', self.launch | {'expected_generation': 2})

    def test_exclusion_change_invalidates_approval(self):
        self.exclude()
        self.call('trial-release', self.preview | {'expected_epoch': 1})
        self.call('restore', {'id': self.target, 'expected_epoch': 1, 'reason': 'source cleared'})
        with self.assertRaises(ServiceError) as rejected:
            self.call('publish', self.launch)
        self.assertEqual(rejected.exception.code, 'review_stale')

    def test_edited_draft_fails_hash_check_and_rolls_back(self):
        self.exclude()
        self.call('trial-release', self.preview | {'expected_epoch': 1})
        original = self.call('inspect-draft', {'draft': 'initial'})['changes']
        other = next(change['item_id'] for change in original if change['item_id'] != self.target)
        self.call('stage-rows', {'draft': 'correction', 'rows': [{'id': other, 'op': 'withdraw'}]})
        with self.assertRaises(ServiceError) as rejected:
            self.call('publish', self.launch)
        self.assertEqual(rejected.exception.code, 'content_changed')
        self.assertEqual(self.call('status')['release']['generation'], 1)
        self.assertIsNone(self.call('review-impact', self.launch)['committed'])

    def test_failed_query_does_not_leave_approval(self):
        with self.assertRaises(ServiceError):
            self.call('trial-release', self.preview | {'queries': [None]})
        with self.assertRaises(ServiceError) as missing:
            self.call('review-impact', self.launch)
        self.assertEqual(missing.exception.status, 404)

    def test_changed_exclusion_before_comparison_is_rejected(self):
        self.exclude()
        with self.assertRaises(ServiceError) as rejected:
            self.call('trial-release', self.preview)
        self.assertEqual(rejected.exception.code, 'epoch_conflict')
