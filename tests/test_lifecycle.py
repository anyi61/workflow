import time

from dispatcher.db import Error
from helpers import RepoCase, card


class LifecycleTests(RepoCase):
    def test_review_blocker_requires_evidence(self):
        self.prepare()
        run = self.begin()
        self.candidate(run)
        self.hub.record_verify(run, "verify")
        suspected = {"severity": "high", "blocks_acceptance": True, "scope": "security"}
        style = {"severity": "low", "blocks_acceptance": False, "message": "rename function"}
        result = self.hub.record_review(run, self.review(run, [suspected, style]), "review")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["pending_validation"], 1)
        self.assertEqual(self.task()["repairs"], 0)

    def test_checks_and_review_share_repair_budget_and_idempotency(self):
        self.prepare()
        run = self.begin()
        self.candidate(run)
        self.hub.record_verify(run, "verify")
        blocker = {"severity": "low", "blocks_acceptance": True, "scope": "acceptance", "file": "output.txt",
                   "line": 1, "trigger": "read output", "evidence": "expected different output", "origin": "original"}
        review = self.review(run, [blocker])
        self.assertFalse(self.hub.record_review(run, review, "review")["accepted"])
        self.assertEqual(self.task()["repairs"], 1)
        self.assertEqual(self.task()["reviews"], 1)
        self.assertTrue(self.hub.record_review(run, review, "review")["duplicate"])
        self.assertEqual(self.task()["repairs"], 1)
        self.dispatch_checkpoint()
        run2 = self.begin(executor="noop")
        self.candidate(run2)
        # A candidate is immutable: changing output then committing requires a new run.
        self.hub.record_verify(run2, "verify")
        self.hub.record_review(run2, self.review(run2, [blocker]), "review")
        self.assertEqual(self.task()["repairs"], 2)
        self.assertEqual(self.task()["infra"], 0)

    def test_review_budget_trips_independently(self):
        self.prepare()
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET review_limit=1 WHERE id='T1'")
        run = self.begin()
        self.candidate(run)
        self.hub.record_verify(run, "verify")
        blocker = {"severity": "high", "blocks_acceptance": True, "scope": "regression", "file": "output.txt",
                   "line": 1, "trigger": "read", "evidence": "strict reasoning"}
        self.hub.record_review(run, self.review(run, [blocker]), "review")
        self.assertEqual(self.task()["state"], "decision")
        self.assertEqual(self.task()["repairs"], 1)
        self.assertEqual(self.task()["reviews"], 1)
        self.assertIn("review_budget_exceeded", [e["category"] for e in self.hub.events()])

    def test_infrastructure_retries_have_separate_budget(self):
        self.prepare()
        for i in range(3):
            result = self.hub.start_run("T1", "crash")
            self.assertTrue(self.hub._wait_cleanup(result["run_id"]))
            self.assertEqual(self.task()["infra"], i + 1)
            if i < 2:
                self.dispatch_checkpoint()
        self.assertEqual(self.task()["state"], "decision")
        self.assertEqual(self.task()["repairs"], 0)
        self.assertEqual(self.task()["reviews"], 0)
        self.assertTrue(self.hub.status()["retrospective_hints"])

    def test_human_decision_adds_one_without_reset(self):
        self.prepare()
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='decision',repairs=3,infra=1,reviews=1 WHERE id='T1'")
        self.hub.decide("T1", "add-repair", "one more attempt", "human")
        t = self.task()
        self.assertEqual((t["state"], t["repair_limit"], t["repairs"], t["reviews"], t["infra"]), ("waiting", 3, 3, 1, 1))
        self.dispatch_checkpoint()
        self.begin()

    def test_human_cannot_resume_before_cleanup(self):
        self.prepare()
        run = self.begin()
        with self.hub.ledger.tx() as db:
            self.hub._pause(db, "T1", run, "test_limit")
            # In the same reserved transaction the worker cannot yet confirm shutdown.
            self.assertFalse(db.execute("SELECT cleanup FROM runs WHERE id=?", (run,)).fetchone()[0])
        self.assertTrue(self.hub._wait_cleanup(run))
        self.hub.decide("T1", "abandon", "stop", "human")
        self.assertEqual(self.task()["state"], "cancelled")

    def test_unconfirmed_cleanup_is_a_hard_gate(self):
        self.prepare()
        run = self.begin()
        self.hub.cancel("T1", "prepare missing cleanup proof")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='decision' WHERE id='T1'")
            db.execute("UPDATE runs SET cleanup=0 WHERE id=?", (run,))
        try:
            with self.assertRaisesRegex(Error, "cleanup"):
                self.hub.decide("T1", "continue", "retry", "human")
            with self.hub.ledger.tx() as db:
                db.execute("UPDATE tasks SET state='waiting' WHERE id='T1'")
            self.dispatch_checkpoint()
            with self.assertRaisesRegex(Error, "cleanup"):
                self.hub.start_run("T1", "build")
        finally:
            with self.hub.ledger.tx() as db:
                db.execute("UPDATE runs SET cleanup=1 WHERE id=?", (run,))

    def test_total_deadline_preserved_on_revision_and_needs_extension(self):
        self.prepare()
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET deadline=? WHERE id='T1'", (time.time() - 1,))
        self.assertEqual(self.task()["state"], "decision")
        self.hub.decide("T1", "continue", "more info", "human")
        self.dispatch_checkpoint()
        with self.assertRaisesRegex(Error, "deadline"):
            self.hub.start_run("T1", "build")
        self.hub.decide("T1", "continue", "extend deadline", "human", {"extend_seconds": 60})
        self.dispatch_checkpoint()
        self.begin()

    def test_old_dispatch_checkpoint_is_not_reused(self):
        self.prepare()
        run = self.hub.start_run("T1", "crash")["run_id"]
        self.assertTrue(self.hub._wait_cleanup(run))
        with self.assertRaisesRegex(Error, "checkpoint"):
            self.hub.start_run("T1", "build")

    def test_verification_idempotent_and_review_cannot_precede_checks(self):
        self.prepare()
        run = self.begin()
        self.candidate(run)
        with self.assertRaisesRegex(Error, "program checks"):
            self.hub.record_review(run, self.review(run), "review")
        self.hub.record_verify(run, "verify")
        self.assertTrue(self.hub.record_verify(run, "verify")["duplicate"])
        self.assertEqual(self.task()["state"], "reviewing")

    def test_unregistered_executor_rejected(self):
        self.prepare()
        with self.assertRaisesRegex(Error, "unknown fixed executor"):
            self.hub.start_run("T1", "echo untrusted")

    def test_late_evidence_retains_old_candidate_after_new_run(self):
        self.prepare()
        run = self.begin()
        old = self.candidate(run)
        self.hub.cancel("T1", "arrange next run")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='waiting' WHERE id='T1'")
        self.dispatch_checkpoint()
        new_run = self.begin(executor="noop")
        current = self.candidate(new_run)
        self.assertNotEqual(old["candidate_id"], current["candidate_id"])
        self.hub.record_review(run, {"findings": []}, "late-old")
        self.hub.record_verify(run, "late-old")
        with self.hub.ledger.read() as db:
            rows = db.execute("SELECT candidate_id FROM evidence WHERE run_id=? AND late=1", (run,)).fetchall()
            self.assertEqual([r[0] for r in rows], [old["candidate_id"], old["candidate_id"]])
        self.assertEqual(self.task()["state"], "checking")

    def test_split_revise_other_decision_options(self):
        self.prepare()
        self.prepare("T2")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='decision' WHERE id='T1'")
        self.hub.decide("T1", "other", "keep paused", "human")
        self.assertEqual(self.task()["state"], "decision")
        c = card()
        c["acceptance"]["main_path"][0]["text"] = "output contains revised greeting"
        self.hub.draft_card("T1", c)
        self.hub.freeze_card("T1", self.base, "approved revised criteria")
        self.hub.decide("T1", "revise", "approved revision", "human")
        self.assertEqual(self.task()["state"], "waiting")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='decision' WHERE id='T1'")
        self.hub.decide("T1", "split", "split into T2", "human", {"children": ["T2"]})
        self.assertEqual(self.task()["state"], "cancelled")
