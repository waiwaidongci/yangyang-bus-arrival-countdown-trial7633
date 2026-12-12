from service.domain import gates
from service.errors import ServiceError
from tests import DomainTestCase


class GateTests(DomainTestCase):
    def setUp(self):
        super().setUp()
        self.open_initial()

    def test_gate_epoch_moves_once_for_identical_state(self):
        self.assertEqual(self.exclude()["epoch"], 1)
        retried = self.exclude(expected=1)
        self.assertFalse(retried["changed"])
        with self.app.storage.connection() as db:
            self.assertEqual(gates.snapshot(db).excluded, {self.target})
            self.assertEqual(gates.epoch(db), 1)

    def test_stale_epoch_rejected(self):
        self.exclude()
        with self.assertRaises(ServiceError) as failed:
            self.call("restore", {"id": self.target, "expected_epoch": 0, "reason": "reinstatement"})
        self.assertEqual(failed.exception.code, "epoch_conflict")
        self.assertTrue(self.call("explain-exclusion", {"id": self.target})["excluded"])

    def test_gate_survives_physical_withdrawal_and_rollback(self):
        self.exclude()
        self.withdraw(self.target)
        self.call("rollback", {"expected_generation": 2, "target_generation": 1})
        result = self.run_lookup()
        self.assertNotIn(self.target, result["decision"]["used"])
        self.assertEqual((result["generation"], result["gate_epoch"]), (3, 1))

    def test_cursor_keeps_intermediate_events(self):
        self.exclude()
        self.call("restore", {"id": self.target, "expected_epoch": 1, "reason": "provision restored"})
        window = self.call("exclusion-history", {"limit": 1})
        after = self.call("exclusion-history", {"after_epoch": window["after_epoch"]})
        self.assertEqual(window["events"][0]["epoch"], 1)
        self.assertTrue(window["has_more"])
        self.assertEqual(after["events"][0]["epoch"], 2)
        self.assertFalse(after["has_more"])
        self.assertEqual(after["excluded_count"], 0)

    def test_unknown_row_cannot_be_excluded(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("exclude", {"id": "unknown/original", "reason": "unsupported record", "expected_epoch": 0})
        self.assertEqual(failed.exception.code, "unknown_item")
        self.assertEqual(self.call("exclusion-history")["events"], [])

    def test_reconciliation_rolls_back_if_any_item_is_unknown(self):
        entries = [{"id": self.target, "excluded": True, "reason": "pending review"},
                   {"id": "missing/item", "excluded": True, "reason": "pending review"}]
        with self.assertRaises(ServiceError):
            self.call("reconcile-exclusions", {"expected_epoch": 0, "items": entries})
        self.assertEqual(self.call("exclusion-history")["epoch"], 0)

    def test_reason_invalid_if_control_characters(self):
        with self.assertRaises(ValueError):
            gates.normalize_reason("bad\nreason")
