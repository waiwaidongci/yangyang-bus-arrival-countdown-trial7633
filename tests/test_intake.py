from service.domain import intake
from service.errors import ServiceError
from tests import DomainTestCase


class IntakeTests(DomainTestCase):
    def test_accept_valid_source_and_quarantine_malformed_row(self):
        body = {"draft": "case", "base_generation": 0, "rows": [self.first, {"id": [], "secret": "private"}]}
        accepted = self.call("stage-rows", body)
        self.assertEqual(accepted["accepted"], [{"id": self.target, "status": "staged"}])
        self.assertEqual([r["offset"] for r in accepted["rejected"]], [2])
        report = self.call("inspect-draft", {"draft": "case"})
        self.assertEqual(report["quarantined_total"], 1)
        self.assertNotIn("private", str(report))

    def test_retry_reuses_canonical_row_and_quarantine(self):
        content = {"draft": "case", "rows": [self.first, None]}
        self.call("stage-rows", content)
        retry = self.call("stage-rows", content)
        self.assertEqual(retry["accepted"][0]["status"], "unchanged")
        self.assertEqual(self.call("inspect-draft", {"draft": "case"})["quarantined_total"], 1)

    def test_duplicate_in_submission_has_row_position(self):
        response = self.call("stage-rows", {"draft": "d", "rows": [self.first, self.first]})
        self.assertEqual(len(response["accepted"]), 1)
        self.assertEqual(response["rejected"][0]["offset"], 2)
        self.assertIn("Duplicate", response["rejected"][0]["reason"])

    def test_change_requires_explicit_replace(self):
        self.call("stage-rows", {"draft": "d", "rows": [self.first]})
        remove = {"draft": "d", "rows": [{"id": self.target, "op": "withdraw"}]}
        declined = self.call("stage-rows", remove)
        self.assertEqual(declined["accepted"], [])
        accepted = self.call("stage-rows", {**remove, "replace": True})
        self.assertEqual(accepted["accepted"], [{"id": self.target, "status": "replaced"}])
        self.assertEqual(self.call("inspect-draft", {"draft": "d"})["changes"][0]["operation"], "withdraw")

    def test_withdrawal_cannot_carry_a_payload(self):
        with self.assertRaisesRegex(ValueError, "only id and op"):
            intake.change_for({"id": "example", "op": "withdraw", "title": "Old input"})

    def test_future_base_is_rejected_without_opening_draft(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("stage-rows", {"draft": "future", "base_generation": 2, "rows": [self.first]})
        self.assertEqual(failed.exception.code, "stale_draft")
        with self.assertRaises(ServiceError) as missing:
            self.call("inspect-draft", {"draft": "future"})
        self.assertEqual(missing.exception.status, 404)

    def test_closed_draft_cannot_be_reopened(self):
        self.open_initial()
        with self.assertRaises(ServiceError) as failed:
            self.call("stage-rows", {"draft": "initial", "rows": [self.first]})
        self.assertEqual(failed.exception.code, "closed_draft")
