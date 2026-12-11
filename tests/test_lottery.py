"""Tests for the lottery score-checking (抽签查谱) feature.

The cases mirror the operating contract in the task brief:
balanced ticket occupancy, the two limits and the economical Pareto choice,
uniform draws, per-round settlement only after all slips arrive, cross-version
reading credit rules, duplicate-return concurrency, queue/manual-review
semantics, restart persistence, HTTP/CLI entry points and the 40-lookup
latency ceiling.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from http.client import HTTPConnection
from unittest import mock

from service.application import Application
from service.cli import main as cli_main
from service.domain import lottery, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play


EW_RECEIPTS = [
    {"id": "e1", "cabinet": "east"},
    {"id": "e2", "cabinet": "east"},
    {"id": "w1", "cabinet": "west"},
    {"id": "w2", "cabinet": "west"},
]
EW_BOOKS = [
    {"name": "east-book", "receipts": ["e1", "e2"]},
    {"name": "west-book", "receipts": ["w1", "w2"]},
]
READINGS = {
    "e1": {"verdict": "error", "position": "measure-1", "meaning": "D pitch",
           "translation": "re", "braille": "⠙"},
    "e2": {"verdict": "correct", "position": "measure-2", "meaning": "E pitch",
           "translation": "mi", "braille": "⠑"},
    "w1": {"verdict": "correct", "position": "measure-3", "meaning": "D pitch",
           "translation": "re", "braille": "⠙"},
    "w2": {"verdict": "error", "position": "measure-4", "meaning": "E pitch",
           "translation": "mi", "braille": "⠑"},
}


def ew_config(**overrides):
    data = {
        "cylinder": "ew-cylinder",
        "score_set": "east-west-set",
        "version": "v1",
        "receipts": EW_RECEIPTS,
        "ticket_count": 4,
        "slots_per_ticket": 2,
        "books": EW_BOOKS,
        "miss_limit": 2,
        "cross_limit": 8,
        "readings": READINGS,
    }
    data.update(overrides)
    return data


class AllocationEngineTests(unittest.TestCase):
    def plan(self, **overrides):
        cfg = lottery.normalize_config(ew_config(**overrides))
        return lottery.plan_payload(cfg["receipts"], cfg["ticket_count"], cfg["slots_per_ticket"],
                                    cfg["books"], cfg["miss_limit"], cfg["cross_limit"],
                                    cfg["preference"])

    def test_canonical_example_pareto_space(self):
        plan = self.plan()  # loose caps -> cross-first chooses X=0, M=2
        metrics = plan["metrics"]
        self.assertEqual((metrics["cross_count"], metrics["worst_miss"]), (0, 2))
        self.assertEqual(metrics["occurrences_per_receipt"], 2)
        # The economical winner is the two doubled cabinet-pure pairs.
        self.assertEqual([t["receipts"] for t in plan["tickets"]],
                         [["e1", "e2"], ["e1", "e2"], ["w1", "w2"], ["w1", "w2"]])
        self.assertEqual(metrics["book_misses"]["east-book"], [3, 4])
        self.assertEqual(metrics["book_misses"]["west-book"], [1, 2])
        self.assertEqual({(p["cross_count"], p["worst_miss"]) for p in plan["frontier"]},
                         {(0, 2), (2, 1), (4, 0)})

    def test_tight_caps_pick_cycle_tradeoff(self):
        plan = self.plan(miss_limit=1, cross_limit=2)
        metrics = plan["metrics"]
        self.assertEqual((metrics["cross_count"], metrics["worst_miss"]), (2, 1))
        self.assertEqual(metrics["book_miss_counts"], {"east-book": 1, "west-book": 1})
        tickets = plan["tickets"]
        self.assertEqual([t["ticket_no"] for t in tickets], [1, 2, 3, 4])
        for ticket in tickets:
            self.assertEqual(len(set(ticket["receipts"])), 2)  # positions differ
            self.assertEqual(len(ticket["receipts"]), 2)

    def test_zero_misses_forces_every_ticket_cross_cabinet(self):
        plan = self.plan(miss_limit=0, cross_limit=4)
        self.assertEqual((plan["metrics"]["cross_count"], plan["metrics"]["worst_miss"]), (4, 0))
        self.assertTrue(all(t["cross_cabinet"] for t in plan["tickets"]))
        self.assertEqual(plan["metrics"]["book_misses"], {"east-book": [], "west-book": []})

    def test_both_caps_impossible_is_reported(self):
        with self.assertRaises(lottery.AllocationInfeasible):
            self.plan(miss_limit=0, cross_limit=0)

    def test_equal_occupancy_for_every_valid_shape(self):
        for m, n, k in [(2, 2, 1), (3, 3, 2), (4, 4, 2), (5, 5, 1), (6, 6, 3),
                        (4, 8, 1), (6, 4, 3), (3, 6, 2)]:
            receipts = [{"id": f"r{i}", "cabinet": f"cab-{i % 3}"} for i in range(m)]
            books = [{"name": f"b{i}", "receipts": [receipts[j]["id"]
                                                    for j in range(m) if j % 3 != i % 3]}
                     for i in range(1, min(6, m) + 1)]
            if (n * k) % m:
                with self.assertRaises(ValueError):
                    lottery.normalize_config({
                        "score_set": "s", "receipts": receipts, "ticket_count": n,
                        "slots_per_ticket": k, "books": books})
                continue
            cfg = lottery.normalize_config({
                "score_set": "s", "receipts": receipts, "ticket_count": n,
                "slots_per_ticket": k, "books": books,
                "miss_limit": n, "cross_limit": n})
            plan = lottery.plan_payload(cfg["receipts"], n, k, cfg["books"], n, n,
                                        cfg["preference"])
            degrees = {rid: 0 for rid in (r["id"] for r in receipts)}
            for ticket in plan["tickets"]:
                self.assertEqual(len(set(ticket["receipts"])), k)
                for rid in ticket["receipts"]:
                    degrees[rid] += 1
            self.assertTrue(all(count == n * k // m for count in degrees.values()),
                            (m, n, k, degrees))

    def test_engine_matches_independent_brute_force_optimum(self):
        from itertools import combinations, product
        receipts = EW_RECEIPTS
        m, n, k = 4, 4, 2
        types = list(combinations(range(m), k))
        books_idx = [{0, 1}, {2, 3}]
        for limit_l, limit_r in [(2, 8), (1, 2), (0, 4)]:
            cfg = lottery.normalize_config(ew_config(miss_limit=limit_l, cross_limit=limit_r))
            plan = lottery.plan_payload(cfg["receipts"], n, k, cfg["books"], limit_l, limit_r,
                                        cfg["preference"])
            best = None
            for ordered in product(range(len(types)), repeat=n):
                chosen = [types[i] for i in ordered]
                degrees = [0] * m
                x_count = 0
                misses = [0, 0]
                for combo in chosen:
                    for j in combo:
                        degrees[j] += 1
                    if len({receipts[j]["cabinet"] for j in combo}) > 1:
                        x_count += 1
                    for b, members in enumerate(books_idx):
                        if set(combo).isdisjoint(members):
                            misses[b] += 1
                if degrees != [2] * m or x_count > limit_r or any(v > limit_l for v in misses):
                    continue
                key = (x_count, max(misses))
                if best is None or key < best:
                    best = key
            self.assertIsNotNone(best)
            self.assertEqual((plan["metrics"]["cross_count"], plan["metrics"]["worst_miss"]), best)

    def test_choice_is_invariant_to_numbering_and_cabinet_relabel(self):
        forward = self.plan()
        reversed_receipts = list(reversed(EW_RECEIPTS))
        relabeled = [{"id": r["id"], "cabinet": "柜-" + r["cabinet"]} for r in reversed_receipts]
        books = [{"name": "东册", "receipts": ["e2", "e1"]},
                 {"name": "西册", "receipts": ["w2", "w1"]}]
        cfg = lottery.normalize_config({
            "cylinder": "relabel", "score_set": "s", "receipts": relabeled,
            "ticket_count": 4, "slots_per_ticket": 2, "books": books,
            "miss_limit": 2, "cross_limit": 8})
        plan = lottery.plan_payload(cfg["receipts"], 4, 2, cfg["books"], 2, 8,
                                    cfg["preference"])
        self.assertEqual(plan["metrics"]["cross_count"], forward["metrics"]["cross_count"])
        self.assertEqual(plan["metrics"]["worst_miss"], forward["metrics"]["worst_miss"])
        self.assertEqual(plan["metrics"]["book_miss_counts"],
                         {"东册": 2, "西册": 2})

    def test_boundary_validation(self):
        base = ew_config()
        for mutation, message in [
            ({"receipts": EW_RECEIPTS[:1]}, "2–6"),
            ({"receipts": EW_RECEIPTS + [{"id": "x", "cabinet": "c"}]}, "2–6"),
            ({"ticket_count": 9}, "ticket_count"),
            ({"ticket_count": 0}, "ticket_count"),
            ({"slots_per_ticket": 4}, "slots_per_ticket"),
            ({"slots_per_ticket": 1, "ticket_count": 2, "books": [{"name": "b", "receipts": ["e1"]}]},
             "equal receipt occupancy"),
            ({"books": EW_BOOKS * 3}, "1–6"),
            ({"books": [{"name": "b", "receipts": ["nope"]}]}, "outside the circled"),
        ]:
            with self.subTest(mutation=mutation):
                with self.assertRaises(ValueError):
                    lottery.normalize_config({**base, **mutation})


class LotteryWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "lottery.db"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def configure(self, **overrides):
        return self.dispatch("configure-lottery-cylinder", ew_config(**overrides))

    def patch_draw(self, ticket_no):
        patcher = mock.patch.object(lottery, "uniform_ticket_number", return_value=ticket_no)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_configure_readback_and_ticket_lookup(self):
        result = self.configure()
        self.assertTrue(result["created"])
        self.assertEqual(result["cylinder"], "ew-cylinder")
        self.assertEqual(len(result["tickets"]), 4)
        again = self.dispatch("configure-lottery-cylinder", ew_config())
        self.assertFalse(again["created"])  # same configuration is idempotent
        readback = self.dispatch("read-lottery-cylinder", {"cylinder": "ew-cylinder"})
        self.assertEqual(readback["tickets"], result["tickets"])
        self.assertEqual(readback["progress"]["draws"], 0)
        ticket = self.dispatch("read-lottery-ticket", {"cylinder": "ew-cylinder", "ticket": 2})
        self.assertEqual(ticket["ticket_no"], 2)
        self.assertEqual(ticket["receipts"], result["tickets"][1]["receipts"])
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("read-lottery-ticket", {"cylinder": "ew-cylinder", "ticket": 9})
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("read-lottery-cylinder", {"cylinder": "ghost"})
        self.assertEqual(caught.exception.code, "cylinder_missing")

    def test_every_ticket_number_is_drawn_with_equal_probability(self):
        counts = {number: 0 for number in range(1, 5)}
        for _ in range(4000):
            counts[lottery.uniform_ticket_number(4)] += 1
        for number, count in counts.items():
            self.assertGreater(count, 700, (number, count))
            self.assertLess(count, 1300, (number, count))
        self.configure()
        drawn = {self.dispatch("draw-lottery-ticket", {"cylinder": "ew-cylinder"})["ticket_no"]
                 for _ in range(40)}
        self.assertTrue(drawn <= {1, 2, 3, 4})

    def test_round_count_is_reported_only_after_all_positions_return(self):
        self.configure(miss_limit=1, cross_limit=2)
        self.patch_draw(1)  # canonical caps (1,2) winner ticket 1 is the east pair
        draw = self.dispatch("draw-lottery-ticket", {"cylinder": "ew-cylinder", "operator": "op"})
        self.assertEqual(draw["ticket_no"], 1)
        self.assertEqual(draw["probability"], 0.25)
        first = self.dispatch("submit-review-return", {
            "return_id": "ret-1-e1", "cylinder": "ew-cylinder", "draw_id": draw["draw_id"],
            "ticket": 1, "receipt": "e1", "verdict": "error", "reading": READINGS["e1"]})
        self.assertFalse(first["complete"])
        self.assertIsNone(first["wrong_count"])
        report = self.dispatch("read-lottery-draw", {"draw_id": draw["draw_id"]})
        self.assertEqual(report["status"], "incomplete")
        self.assertIsNone(report["wrong_count"])
        second = self.dispatch("submit-review-return", {
            "return_id": "ret-1-e2", "cylinder": "ew-cylinder", "draw_id": draw["draw_id"],
            "ticket": 1, "receipt": "e2", "verdict": "correct", "reading": READINGS["e2"]})
        self.assertTrue(second["complete"])
        self.assertEqual(second["wrong_count"], 1)
        settled = self.dispatch("read-lottery-draw", {"draw_id": draw["draw_id"]})
        self.assertEqual(settled["status"], "settled")
        self.assertEqual(settled["wrong_count"], 1)
        self.assertEqual(settled["wrong_receipts"], ["e1"])
        report = self.dispatch("lottery-cylinder-report", {"cylinder": "ew-cylinder"})
        self.assertEqual(report["settled_rounds"], 1)
        self.assertEqual(report["wrong_findings_total"], 1)

    def test_same_return_slip_concurrent_dedup_and_conflicting_answer(self):
        self.configure(miss_limit=1, cross_limit=2)
        self.patch_draw(1)

        def submit(return_id, verdict, reading, barrier=None, receipt="e1"):
            if barrier is not None:
                barrier.wait()
            try:
                result = self.dispatch("submit-review-return", {
                    "return_id": return_id, "cylinder": "ew-cylinder",
                    "ticket": 1, "receipt": receipt, "verdict": verdict, "reading": reading})
                return ("ok", result)
            except ServiceError as exc:
                return ("error", exc)

        # Two people hand in the identical slip at the same instant: one record.
        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(
                lambda _: submit("same-slip", "error", READINGS["e1"], barrier), range(2)))
        created = [result for kind, result in outcomes if kind == "ok" and not result["duplicated"]]
        duplicated = [result for kind, result in outcomes if kind == "ok" and result["duplicated"]]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(duplicated), 1)
        with self.app.storage.connection() as db:
            rows = db.execute("SELECT COUNT(*) AS c FROM lottery_return WHERE return_id='same-slip'").fetchone()
            self.assertEqual(rows["c"], 1)

        # The same slip id with a different answer submitted concurrently is returned.
        # Use the other position of ticket 1 (e2) so the position is not already covered.
        barrier2 = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            conflict = list(pool.map(
                lambda pair: submit("clashing-slip", pair[0], pair[1], barrier2, receipt="e2"),
                [("error", READINGS["e2"]), ("correct", READINGS["e2"])]))
        statuses = sorted(kind for kind, _ in conflict)
        self.assertEqual(statuses, ["error", "ok"])
        error = next(exc for kind, exc in conflict if kind == "error")
        self.assertEqual(error.status, 409)
        self.assertEqual(error.code, "duplicate_return_answer")
        with self.app.storage.connection() as db:
            row = db.execute("SELECT verdict,receipt_id FROM lottery_return "
                              "WHERE return_id='clashing-slip'").fetchone()
            self.assertEqual(row["receipt_id"], "e2")
            self.assertIn(row["verdict"], {"error", "correct"})
            count = db.execute("SELECT COUNT(*) AS c FROM lottery_return WHERE return_id='clashing-slip'").fetchone()
            self.assertEqual(count["c"], 1)

    def test_version_reading_equivalence_credit_and_queue_rules(self):
        # m=2,n=2,k=1 gives one receipt per ticket and a deterministic layout.
        cfg = lottery.normalize_config({
            "cylinder": "version-cyl", "score_set": "version-set", "version": "v1",
            "receipts": [{"id": "rA", "cabinet": "east"}, {"id": "rB", "cabinet": "west"}],
            "ticket_count": 2, "slots_per_ticket": 1,
            "books": [{"name": "old-book", "receipts": ["rA"]}],
            "miss_limit": 1, "cross_limit": 2,
            "readings": {"rA": READINGS["e1"], "rB": READINGS["e2"]}})
        self.dispatch("configure-lottery-cylinder", cfg["digest_payload"] | {"cylinder": "version-cyl"})
        self.patch_draw(1)  # ticket 1 carries rA
        draw = self.dispatch("draw-lottery-ticket", {"cylinder": "version-cyl"})
        self.assertEqual(draw["ticket"]["receipts"], ["rA"])
        ret = self.dispatch("submit-review-return", {
            "return_id": "va-ret-1", "cylinder": "version-cyl", "draw_id": draw["draw_id"],
            "ticket": 1, "receipt": "rA", "verdict": "error", "reading": READINGS["e1"]})
        self.assertEqual(ret["credit"]["status"], "credited")
        queue = self.dispatch("pending-review-queue", {"score_set": "version-set"})
        by_id = {item["receipt"]: item for item in queue["queue"]}
        self.assertEqual(by_id["rA"]["status"], "credited_lottery")
        self.assertEqual(by_id["rB"]["status"], "pending")

        same = json.loads(json.dumps({"rA": READINGS["e1"], "rB": READINGS["e2"]}))
        self.dispatch("publish-lottery-score-version",
                      {"score_set": "version-set", "version": "v2", "readings": same})
        changed = json.loads(json.dumps(same))
        changed["rA"]["position"] = "measure-1-revised"
        self.dispatch("publish-lottery-score-version",
                      {"score_set": "version-set", "version": "v3", "readings": changed})
        reverted = json.loads(json.dumps(same))
        self.dispatch("publish-lottery-score-version",
                      {"score_set": "version-set", "version": "v4", "readings": reverted})

        queue = self.dispatch("pending-review-queue", {"score_set": "version-set"})
        by_id = {item["receipt"]: item for item in queue["queue"]}
        self.assertEqual(by_id["rA"]["status"], "pending")
        self.assertEqual(by_id["rA"]["reason"], "reading_changed_between_versions")
        self.assertEqual(by_id["rA"]["lottery_credit"]["diverged_generations"], [3])
        # The original ticket's settled count is immutable after the version churn.
        report = self.dispatch("read-lottery-draw", {"draw_id": draw["draw_id"]})
        self.assertEqual(report["wrong_count"], 1)

        # A late record for a fresh round still settles against the original ticket.
        late_draw = self.dispatch("draw-lottery-ticket", {"cylinder": "version-cyl"})
        late = self.dispatch("submit-review-return", {
            "return_id": "va-ret-late", "cylinder": "version-cyl", "draw_id": late_draw["draw_id"],
            "ticket": 1, "receipt": "rA", "verdict": "error", "reading": READINGS["e1"],
            "checked_version": "v1"})
        self.assertEqual(late["round"]["wrong_count"], 1)
        self.assertEqual(late["credit"]["status"], "diverged")

        # A current-edition manual review remains valid and clears the queue item.
        manual = self.dispatch("record-manual-review", {
            "score_set": "version-set", "receipt": "rA", "examiner": "curator-chen",
            "verdict": "error", "version": "v4"})
        self.assertTrue(manual["created"])
        queue = self.dispatch("pending-review-queue", {"score_set": "version-set"})
        by_id = {item["receipt"]: item for item in queue["queue"]}
        self.assertEqual(by_id["rA"]["status"], "reviewed_manual")
        self.assertEqual(by_id["rA"]["manual_review"]["examiner"], "curator-chen")
        with self.assertRaises(ServiceError) as stale:
            self.dispatch("record-manual-review", {
                "score_set": "version-set", "receipt": "rB", "examiner": "clerk", "version": "v1"})
        self.assertEqual(stale.exception.code, "manual_review_stale")

        # State survives reopening the database.
        reopened = Application(self.path, workflow.configure, workflow.ACTIONS)
        queue2 = reopened.dispatch("pending-review-queue", {"score_set": "version-set"})[0]
        by_id2 = {item["receipt"]: item for item in queue2["queue"]}
        self.assertEqual(by_id2["rA"]["status"], "reviewed_manual")
        cylinder = reopened.dispatch("read-lottery-cylinder", {"cylinder": "version-cyl"})[0]
        self.assertEqual(cylinder["progress"]["draws"], 2)

    def test_two_operators_twenty_rounds_each_stay_consistent(self):
        self.configure(miss_limit=2, cross_limit=8)  # canonical winner: cabinet-pure pairs
        errors = []
        lock = threading.Lock()

        def worker(worker_id):
            for round_index in range(20):
                try:
                    draw = self.dispatch("draw-lottery-ticket",
                                         {"cylinder": "ew-cylinder", "operator": f"op-{worker_id}"})
                    looked = self.dispatch("read-lottery-ticket",
                                           {"cylinder": "ew-cylinder", "ticket": draw["ticket_no"]})
                    self.assertEqual(looked["ticket_no"], draw["ticket_no"])
                    receipts = draw["ticket"]["receipts"]
                    expected_wrong = 0
                    for rid in receipts:
                        reading = READINGS[rid]
                        if reading["verdict"] == "error":
                            expected_wrong += 1
                        self.dispatch("submit-review-return", {
                            "return_id": f"w{worker_id}-r{round_index}-{rid}",
                            "cylinder": "ew-cylinder", "draw_id": draw["draw_id"],
                            "ticket": draw["ticket_no"], "receipt": rid,
                            "verdict": reading["verdict"], "reading": reading,
                            "examiner": f"op-{worker_id}"})
                    report = self.dispatch("read-lottery-draw", {"draw_id": draw["draw_id"]})
                    if (report["ticket_no"] != draw["ticket_no"]
                            or report["checked_receipts"] != receipts
                            or report["wrong_count"] != expected_wrong
                            or not report["complete"]):
                        with lock:
                            errors.append((worker_id, round_index, report, expected_wrong))
                except Exception as exc:  # noqa: BLE001 - record any divergence for assertion
                    with lock:
                        errors.append(repr(exc))

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker, worker_id) for worker_id in (1, 2)]
            # A mid-run edition publication (same readings) must not disturb counts.
            time.sleep(0.05)
            self.dispatch("publish-lottery-score-version",
                          {"score_set": "east-west-set", "version": "v2", "readings": READINGS})
            for future in futures:
                future.result(timeout=60)
        self.assertEqual(errors, [])
        report = self.dispatch("lottery-cylinder-report", {"cylinder": "ew-cylinder"})
        self.assertEqual(report["progress"]["draws"], 40)
        self.assertEqual(report["settled_rounds"], 40)
        # The canonical loose-cap winner only uses the two cabinet-pure pairs,
        # and each pair contains exactly one fixture wrong receipt (e1 or w2).
        self.assertEqual(report["wrong_findings_total"], 40)

    def test_forty_ticket_lookups_38th_fastest_within_100ms(self):
        self.configure(miss_limit=1, cross_limit=2)
        for ticket_no in range(1, 5):  # warm up caches/connections
            self.dispatch("read-lottery-ticket", {"cylinder": "ew-cylinder", "ticket": ticket_no})
        durations = []
        for index in range(40):
            ticket_no = index % 4 + 1
            started = time.perf_counter()
            self.dispatch("read-lottery-ticket", {"cylinder": "ew-cylinder", "ticket": ticket_no})
            durations.append(time.perf_counter() - started)
        durations.sort()
        self.assertLess(durations[37], 0.100,
                        f"38th fastest lookup took {durations[37] * 1000:.2f} ms; "
                        f"slowest {durations[-1] * 1000:.2f} ms")

    def test_infeasible_configuration_is_structured_conflict(self):
        with self.assertRaises(ServiceError) as caught:
            self.configure(cylinder="impossible", miss_limit=0, cross_limit=0)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "lottery_allocation_infeasible")
        self.assertIn("miss_limit", caught.exception.details)

    def test_error_book_recheck_by_name_and_missed_ticket_numbers(self):
        self.configure(miss_limit=1, cross_limit=2)
        report = self.dispatch("read-lottery-error-book",
                               {"cylinder": "ew-cylinder", "book": "east-book"})
        self.assertEqual(report["miss_count"], 1)
        self.assertEqual(report["missed_ticket_numbers"], [4])
        self.assertTrue(report["within_limit"])
        self.assertEqual(report["missed_tickets"][0]["ticket_no"], 4)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("read-lottery-error-book", {"cylinder": "ew-cylinder", "book": "nope"})
        self.assertEqual(caught.exception.code, "error_book_missing")


class LotteryHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / "http.db", workflow.configure, workflow.ACTIONS)
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = threading.Thread(target=cls.api.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)
        cls.app = app

    def request(self, method, path, body=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        payload = json.dumps(body).encode() if body is not None else b"{}"
        conn.request(method, path, payload, {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_list_and_configure_over_http(self):
        status, body = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        for name in ("configure-lottery-cylinder", "draw-lottery-ticket",
                     "submit-review-return", "pending-review-queue"):
            self.assertIn(name, body["actions"])
        status, body = self.request("POST", "/v1/actions/configure-lottery-cylinder", ew_config(
            cylinder="http-cyl", miss_limit=1, cross_limit=2))
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["created"])
        status, body = self.request("POST", "/v1/actions/read-lottery-ticket",
                                    {"cylinder": "http-cyl", "ticket": 1})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["ticket_no"], 1)
        status, body = self.request("POST", "/v1/actions/configure-lottery-cylinder",
                                     ew_config(cylinder="http-bad", miss_limit=0, cross_limit=0))
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "lottery_allocation_infeasible")


class LotteryCliTests(unittest.TestCase):
    def test_cli_configure_and_readback(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_path = Path(directory.name) / "cli.db"
        config_path = Path(directory.name) / "cfg.json"
        config_path.write_text(json.dumps(ew_config(cylinder="cli-cyl",
                                                    miss_limit=1, cross_limit=2)),
                               encoding="utf-8")
        import contextlib
        import io
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cli_main(["--db", str(db_path), "configure-lottery-cylinder",
                             "--input", str(config_path)])
        self.assertEqual(code, 0)
        envelope = json.loads(stdout.getvalue())
        self.assertEqual(envelope["result"]["cylinder"], "cli-cyl")
        self.assertEqual(envelope["result"]["cross_count"], 2)

        stdout2 = io.StringIO()
        with contextlib.redirect_stdout(stdout2):
            code = cli_main(["--db", str(db_path), "read-lottery-cylinder",
                             "--json", json.dumps({"cylinder": "cli-cyl"})])
        self.assertEqual(code, 0)
        readback = json.loads(stdout2.getvalue())["result"]
        self.assertEqual(len(readback["tickets"]), 4)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = cli_main(["--db", str(db_path), "configure-lottery-cylinder", "--json",
                            json.dumps(ew_config(cylinder="cli-bad",
                                                miss_limit=0, cross_limit=0))])
        self.assertEqual(code, 2)
        self.assertIn("lottery_allocation_infeasible", stderr.getvalue())


class LotteryScenarioFixtureTests(unittest.TestCase):
    def test_lottery_demo_fixture_plays_end_to_end(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "scenario.db", workflow.configure, workflow.ACTIONS)
        steps = load_steps(Path(__file__).resolve().parents[1] / "fixtures" / "lottery-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        expected_audits = len(steps) - sum(1 for step in steps if step.error is not None)
        self.assertEqual(len(app.recent_actions()), expected_audits)


if __name__ == "__main__":
    unittest.main()
