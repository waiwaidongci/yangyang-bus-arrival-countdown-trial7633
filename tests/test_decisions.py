from service.domain import decisions
from service.errors import ServiceError
from tests import DomainTestCase


class DecisionTests(DomainTestCase):
    def setUp(self):
        super().setUp()
        self.open_initial()

    def test_results_pin_manifest_policy_and_both_versions(self):
        response = self.run_lookup(expected_generation=1, expected_epoch=0, save_receipt=True)
        self.assertEqual(response["release_manifest"], self.call("status")["release"]["manifest"])
        self.assertEqual(response["policy_hash"], decisions.POLICY_HASH)
        expected = self.input["normal"]
        self.assertEqual({key: response["decision"][key] for key in expected}, expected)
        checked = self.call("review-receipt", {"receipt": response["receipt"], **self.query_body})
        self.assertTrue(checked["verified"])

    def test_old_receipt_invalidates_and_stays_invalid_after_restore(self):
        original = self.run_lookup(save_receipt=True)
        self.exclude()
        changed = self.run_lookup()
        self.assertNotEqual(changed["decision"], original["decision"])
        action = {"receipt": original["receipt"], **self.query_body}
        self.assertEqual(self.call("review-receipt", action)["reasons"], ["exclusions_changed"])
        self.call("restore", {"id": self.target, "expected_epoch": 1, "reason": "formal review complete"})
        self.assertFalse(self.call("review-receipt", action)["valid"])

    def test_release_change_invalidates_receipt_even_if_rolled_back(self):
        token = self.run_lookup(save_receipt=True)["receipt"]
        self.withdraw(self.target)
        self.call("rollback", {"expected_generation": 2, "target_generation": 1})
        result = self.call("review-receipt", {"receipt": token})
        self.assertEqual(result["reasons"], ["release_changed"])
        self.assertEqual((result["generation"], result["current_generation"]), (1, 3))

    def test_compare_and_swap_protects_caller_from_new_gate_epoch(self):
        self.exclude()
        with self.assertRaises(ServiceError) as failed:
            self.run_lookup(expected_generation=1, expected_epoch=0)
        self.assertEqual(failed.exception.code, "epoch_conflict")
        self.assertEqual(self.call("coverage")["overall"]["total"], 0)

    def test_receipt_cannot_validate_altered_request(self):
        receipt = self.run_lookup(save_receipt=True)["receipt"]
        with self.assertRaises(ServiceError) as failed:
            self.call("review-receipt", {"receipt": receipt, "query": {"invalid": "other query"}})
        self.assertEqual(failed.exception.code, "different_query")

    def test_receipts_metadata_does_not_store_result(self):
        token = self.run_lookup(save_receipt=True)["receipt"]
        report = self.call("recent-receipts", {"limit": 1})
        listed, = report["receipts"]
        self.assertEqual(listed["receipt"], token)
        self.assertNotIn("decision", listed)
        self.assertNotIn("terms_hash", listed)
        self.assertEqual(self.call("recent-receipts", {"before": report["before"]})["receipts"], [])
