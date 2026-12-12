"""End-to-end contracts for the evening-peak countdown rotation."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from tests import FIXTURE_DIRECTORY

CLUSTERS = list("ABCDEF")
STOPS = ("up", "down")


def trial(cluster):
    return {"id": f"trial-{cluster}", "kind": "trial", "cluster": cluster, "lane": "eta",
            "version": 4, "stops": list(STOPS), "salt": "evening", "from": 0, "until": 10000,
            "exposure": 10000, "countdown": 10000, "minimum": 3, "ttl": 300, "max_error": 60}


def arrivals(cluster):
    return [{"id": f"arr-{cluster}-{run}", "kind": "arrival", "cluster": cluster, "lane": "eta",
             "version": 4, "run": run, "revision": 1, "predicted": 995 + index,
             "observed": 995 + index} for index, run in enumerate(("r1", "r2", "r3"))]


def baseline():
    rows = []
    for cluster in CLUSTERS:
        rows.append(trial(cluster))
        rows.extend(arrivals(cluster))
    return rows


def rotation_row():
    return {"id": "peak", "kind": "rotation",
            **json.loads((FIXTURE_DIRECTORY / "rotation.json").read_text())}


class RotationApplication(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "rotation.db", configure, ACTIONS, REPLAY_ACTIONS)

    def call(self, action, body=None):
        return self.app.dispatch(action, body if body is not None else {})[0]

    def seed(self):
        self.call("stage-rows", {"draft": "initial", "rows": baseline()})
        self.call("publish", {"draft": "initial", "expected_generation": 0})
        self.call("stage-rows", {"draft": "peak", "base_generation": 1, "rows": [rotation_row()]})

    def review(self, **extra):
        body = {"draft": "peak", "expected_generation": 1, "review": "trial-1",
                "expected_epoch": 0, "max_impacts": 1,
                "queries": [{"at": 1000, "cluster": "A", "lane": "eta", "stop": "up"}],
                "rotation": {}}
        return self.call("trial-release", body | extra)

    def publish(self):
        self.review()
        return self.call("publish", {"draft": "peak", "expected_generation": 1, "review": "trial-1"})

    def board(self, at, cluster, stop="up"):
        return self.call("assign-arrival-display",
                         {"query": {"at": at, "cluster": cluster, "lane": "eta", "stop": stop}})["decision"]

    def correction(self):
        rows = baseline()
        rows.append({"id": "old-B", "kind": "arrival", "cluster": "B", "lane": "eta",
                     "version": 4, "run": "r1", "revision": 1, "predicted": 875, "observed": 995})
        rows.append({"id": "fix-B", "kind": "arrival", "cluster": "B", "lane": "eta",
                     "version": 4, "run": "r1", "revision": 2, "predicted": 995, "observed": 995})
        self.call("stage-rows", {"draft": "initial", "rows": rows})
        self.call("publish", {"draft": "initial", "expected_generation": 0})
        self.call("stage-rows", {"draft": "peak", "base_generation": 1, "rows": [rotation_row()]})
        self.publish()

    def test_trial_reports_counts_and_every_pause_scenario(self):
        self.seed()
        self.review()
        plan = self.call("rotation-plan", {"review": "trial-1"})
        self.assertEqual((plan["benefit"], plan["worst_case"]), (140, 120))
        self.assertEqual(plan["rounds"], [["B", "C", "F"], ["A", "B", "C"],
                                          ["D", "E", "F"], ["A", "D", "E"]])
        self.assertEqual(len(plan["scenarios"]), 16)
        combos = {tuple(sorted(s["paused"].items())) for s in plan["scenarios"]}
        self.assertEqual(len(combos), 16)

    def test_published_boards_follow_the_planned_slates(self):
        self.seed()
        self.publish()
        plan = self.call("rotation-plan", {"review": "trial-1"})
        for index, at in enumerate((1000, 1010, 1020, 1030)):
            for cluster in CLUSTERS:
                mode = self.board(at, cluster)["mode"]
                expected = "countdown" if cluster in plan["rounds"][index] else "timetable"
                self.assertEqual(mode, expected, (at, cluster))
                for stop in STOPS:
                    self.assertEqual(self.board(at, cluster, stop)["mode"], expected)

    def test_same_messages_produce_the_same_slate_under_concurrency(self):
        self.seed()
        self.publish()
        jobs = [(at, cluster) for at in (1000, 1010, 1020, 1030) for cluster in CLUSTERS]
        rounds = {}
        latencies = []

        def query(job):
            at, cluster = job
            start = time.perf_counter()
            result = self.board(at, cluster, "up")
            elapsed = (time.perf_counter() - start) * 1000
            return job, tuple(result["rotation"]["round"]), elapsed, self.board(at, cluster, "down")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(query, jobs))
        for (at, cluster), slate, elapsed, other in results:
            latencies.append(elapsed)
            rounds.setdefault((at, cluster), set()).add(slate)
            self.assertEqual(other["rotation"]["round"], list(slate))
        self.assertTrue(all(len(values) == 1 for values in rounds.values()))
        latencies.sort()
        self.assertLessEqual(latencies[int(0.95 * len(latencies)) - 1], 150)

    def test_paused_correction_only_drops_its_group_for_that_round(self):
        self.correction()
        self.assertEqual(self.board(1010, "B")["mode"], "countdown")
        self.call("exclude", {"id": "fix-B", "reason": "调度停用该站群的到站更正", "expected_epoch": 0})
        paused = self.board(1010, "B")
        self.assertEqual((paused["mode"], paused["reason"]), ("timetable", "error_circuit_open"))
        self.assertEqual(paused["rotation"]["round"], ["A", "C"])
        self.assertEqual(self.board(1010, "A")["mode"], "countdown")
        self.call("restore", {"id": "fix-B", "reason": "下个时刻前恢复更正", "expected_epoch": 1})
        self.assertEqual(self.board(1010, "B")["mode"], "countdown")
        self.assertEqual(self.board(1020, "B")["mode"], "timetable")
        self.assertEqual(self.board(1020, "D")["mode"], "countdown")

    def test_restoring_the_correction_leaves_the_planned_slate_intact(self):
        self.correction()
        self.call("exclude", {"id": "fix-B", "reason": "调度停用该站群的到站更正", "expected_epoch": 0})
        self.assertEqual(self.board(1010, "B")["mode"], "timetable")
        self.call("restore", {"id": "fix-B", "reason": "下个时刻前恢复更正", "expected_epoch": 1})
        self.assertEqual(self.board(1010, "A")["rotation"]["planned"], ["A", "B", "C"])
        self.assertEqual(self.board(1010, "B")["mode"], "countdown")

    def test_pause_and_restore_leave_other_groups_slates_untouched(self):
        self.correction()
        baseline_rounds = {cluster: self.board(1010, cluster)["rotation"]["round"]
                           for cluster in ("A", "C")}
        self.call("exclude", {"id": "fix-B", "reason": "调度停用该站群的到站更正", "expected_epoch": 0})
        self.call("restore", {"id": "fix-B", "reason": "下个时刻前恢复更正", "expected_epoch": 1})
        for cluster, slate in baseline_rounds.items():
            self.assertEqual(self.board(1010, cluster)["rotation"]["round"], slate)
        self.assertEqual(self.board(1010, "A")["rotation"]["planned"], ["A", "B", "C"])


class CountdownCoverage(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "coverage.db", configure, ACTIONS, REPLAY_ACTIONS)
        rows = baseline()
        rows.append({"id": "arr-D-bad", "kind": "arrival", "cluster": "D", "lane": "eta",
                     "version": 4, "run": "bad", "revision": 1, "predicted": 500, "observed": 995})
        for cluster in ("E", "F"):
            rows.append({"id": f"lock-{cluster}", "kind": "lock", "cluster": cluster, "lane": "eta",
                         "from": 0, "until": 10000, "owner": "campaign"})
        self.call("stage-rows", {"draft": "initial", "rows": rows})
        self.call("publish", {"draft": "initial", "expected_generation": 0})

    def call(self, action, body=None):
        return self.app.dispatch(action, body if body is not None else {})[0]

    def test_ready_rate_is_diluted_but_countdown_rate_is_not(self):
        for at in (1000, 1010, 1020, 1030):
            for cluster in CLUSTERS:
                for stop in STOPS:
                    self.call("assign-arrival-display",
                              {"query": {"at": at, "cluster": cluster, "lane": "eta", "stop": stop}})
        first = self.call("coverage", {"window": 200})
        self.assertEqual(first["overall"]["ready_rate"], 0.666667)
        self.assertEqual(first["overall"]["countdown_rate"], 0.5)
        for _ in range(48):
            self.call("assign-arrival-display",
                      {"query": {"at": 1000, "cluster": "A", "lane": "eta", "stop": "up"}})
        repeated = self.call("coverage", {"window": 500})
        self.assertEqual(repeated["overall"]["ready_rate"], 0.833333)
        self.assertEqual(repeated["overall"]["countdown_rate"], 0.5)
        self.assertEqual(repeated["overall"]["boards"], 48)
        self.assertEqual(repeated["overall"]["countdown_boards"], 24)
