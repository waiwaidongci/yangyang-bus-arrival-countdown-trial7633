from concurrent.futures import ThreadPoolExecutor

from service.domain import releases
from service.errors import ServiceError
from tests import DomainTestCase


class ReleaseTests(DomainTestCase):
    def test_unpublished_rows_are_invisible(self):
        self.call("stage-rows", {"draft": "d", "rows": self.sample})
        view = self.run_lookup()
        self.assertEqual(view["generation"], 0)
        self.assertEqual(view["availability"], "empty_release")

    def test_incremental_withdrawal_and_monotonic_rollback(self):
        first = self.open_initial()
        reduced = self.withdraw(self.target)
        self.assertEqual(reduced["item_count"], first["item_count"] - 1)
        self.assertNotEqual(reduced["manifest"], first["manifest"])
        restored = self.call("rollback", {"target_generation": 1, "expected_generation": 2})
        self.assertEqual(restored["manifest"], first["manifest"])
        self.assertEqual((restored["generation"], restored["source_generation"], restored["previous_generation"]), (3, 1, 2))
        with self.app.storage.connection() as db:
            self.assertEqual(releases.rows_for(db, 1), releases.rows_for(db, 3))
            self.assertNotIn(self.target, releases.rows_for(db, 2))

    def test_no_effect_draft_keeps_head(self):
        self.open_initial()
        self.call("stage-rows", {"draft": "same", "rows": [self.first]})
        with self.assertRaises(ServiceError) as failed:
            self.call("publish", {"draft": "same", "expected_generation": 1})
        self.assertEqual(failed.exception.code, "no_effect")
        self.assertEqual(self.call("release-history")["current_generation"], 1)

    def test_invalid_withdrawal_does_not_commit_other_changes(self):
        self.call("stage-rows", {"draft": "d", "rows": [self.first, {"id": "missing", "op": "withdraw"}]})
        with self.assertRaises(ServiceError) as failed:
            self.call("publish", {"draft": "d", "expected_generation": 0})
        self.assertEqual(failed.exception.code, "unknown_withdrawal")
        self.assertEqual(self.call("release-history")["current_generation"], 0)

    def test_only_one_concurrent_release_can_move_the_head(self):
        for name in ("one", "two"):
            self.call("stage-rows", {"draft": name, "rows": self.sample})

        def publish(name):
            try:
                return self.call("publish", {"draft": name, "expected_generation": 0})["generation"]
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(publish, ("one", "two")))
        self.assertCountEqual(results, [1, "generation_conflict"])

    def test_history_page_excludes_cursor_generation(self):
        self.open_initial()
        self.withdraw(self.target)
        first = self.call("release-history", {"limit": 1})
        second = self.call("release-history", {"limit": 1, "before_generation": first["before_generation"]})
        self.assertEqual(first["releases"][0]["generation"], 2)
        self.assertEqual(second["releases"][0]["generation"], 1)

    def test_closed_draft_retry_uses_original_request_key(self):
        self.call("stage-rows", {"draft": "d", "rows": self.sample})
        body = {"draft": "d", "expected_generation": 0}
        initial, replay = self.app.dispatch("publish", body, "release:one")
        repeated, replay2 = self.app.dispatch("publish", body, "release:one")
        self.assertEqual(initial, repeated)
        self.assertFalse(replay)
        self.assertTrue(replay2)
