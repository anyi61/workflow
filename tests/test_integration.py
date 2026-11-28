import json
import subprocess
from unittest import mock

from dispatcher.db import Error
from dispatcher.gitops import git
from dispatcher.integration import integrate, recover
from helpers import RepoCase, cli_args


class MechanismTests(RepoCase):
    def test_concurrent_cli_dispatch_has_single_active_run(self):
        self.prepare()
        argv = cli_args(self.state, "start-run", "--task", "T1", "--executor", "build")
        a = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        b = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ao, ae = a.communicate(timeout=15)
        bo, be = b.communicate(timeout=15)
        self.assertEqual(sorted([a.returncode, b.returncode]), [0, 2], (ao, ae, bo, be))
        self.assertEqual(sum(r["active"] for r in self.hub.status()["runs"]), 1)
        with self.assertRaises(Error):
            self.hub.start_run("T1", "build")

    def test_three_failures_revoke_and_archive_late_results(self):
        self.config["checks"]["unit"]["argv"] = [__import__("sys").executable, "-c", "raise SystemExit(1)"]
        self.prepare()
        for i in range(3):
            run = self.begin()
            self.candidate(run)
            result = self.hub.record_verify(run, "verify")
            self.assertFalse(result["result"]["passed"])
            self.assertTrue(self.hub._wait_cleanup(run))
            self.assertEqual(self.task()["repairs"], i + 1)
            if i < 2:
                self.assertEqual(self.task()["state"], "waiting")
                self.dispatch_checkpoint()
        self.assertEqual(self.task()["state"], "decision")
        before = self.task()
        result = self.hub.record_review(run, {"findings": []}, "late-review")
        self.assertTrue(result["late"])
        self.assertTrue(self.hub.record_verify(run, "late-verify")["late"])
        self.assertTrue(self.hub.record_candidate(run)["late"])
        self.assertEqual(self.task(), before)
        with self.hub.ledger.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evidence WHERE late=1").fetchone()[0], 2)
            self.assertFalse(db.execute("SELECT active FROM runs WHERE id=?", (run,)).fetchone()[0])

    def test_dirty_workspace_rejects_integration(self):
        self.ready()
        with (self.wt / "output.txt").open("a") as f:
            f.write(" ")
        with self.assertRaisesRegex(Error, "dirty"):
            integrate(self.hub, "T1")
        self.assertEqual(self.task()["state"], "ready")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_config_fingerprint_and_commit_are_bound(self):
        run = self.ready()
        (self.wt / "test.json").write_text('{"mode":"changed"}', encoding="utf-8")
        with self.assertRaises(Error):
            integrate(self.hub, "T1")
        git(self.wt, "add", "test.json")
        git(self.wt, "commit", "-m", "tampered config")
        with self.assertRaisesRegex(Error, "commit changed"):
            integrate(self.hub, "T1")

    def test_fingerprint_rejects_ignored_lock_change_with_clean_head(self):
        self.config["lock_files"].append("ignored/env.lock")
        self.ready()
        (self.wt / "ignored").mkdir()
        (self.wt / "ignored" / "env.lock").write_text("tampered environment")
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        with self.assertRaisesRegex(Error, "fingerprint changed"):
            integrate(self.hub, "T1")

    def test_test_config_fingerprint_rejects_hidden_index_change(self):
        self.ready()
        git(self.wt, "update-index", "--assume-unchanged", "test.json")
        (self.wt / "test.json").write_text('{"mode":"hidden-change"}')
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        try:
            with self.assertRaisesRegex(Error, "fingerprint changed"):
                integrate(self.hub, "T1")
        finally:
            git(self.wt, "update-index", "--no-assume-unchanged", "test.json")

    def test_full_flow_integrates_git_and_recovers_from_new_process(self):
        states = []
        self.prepare()
        states.append(self.task()["state"])
        run = self.begin()
        states.append(self.task()["state"])
        self.candidate(run)
        states.append(self.task()["state"])
        self.hub.record_verify(run, "checks")
        states.append(self.task()["state"])
        self.hub.record_review(run, self.review(run), "review")
        states.append(self.task()["state"])
        self.hub.checkpoint("T1", "collect", {"completed": "all", "obstacles": "none", "next_step": "integrate"}, run)
        result = integrate(self.hub, "T1")
        states.append(self.task()["state"])
        self.assertEqual(states, ["waiting", "executing", "checking", "reviewing", "ready", "done"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), result["commit"])
        self.assertEqual((self.repo / "output.txt").read_text(), "done")
        recovered = self.cli("status", "--task", "T1")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(json.loads(recovered.stdout)["result"]["tasks"][0]["state"], "done")
        with self.hub.ledger.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evidence WHERE late=0").fetchone()[0], 2)

    def test_pending_integration_recovery_after_git_changed(self):
        self.ready()
        from dispatcher import gitops
        real = gitops.git
        def interrupted(path, *args, **kwargs):
            result = real(path, *args, **kwargs)
            if args and args[0] == "merge":
                raise Error("simulated crash after Git moved")
            return result
        with mock.patch("dispatcher.gitops.git", side_effect=interrupted):
            with self.assertRaises(Error):
                integrate(self.hub, "T1")
        self.assertEqual(recover(self.hub)["state"], "done")

    def test_pending_integration_recovery_before_git_changed(self):
        self.ready()
        from dispatcher import gitops
        real = gitops.git
        def interrupted(path, *args, **kwargs):
            if args and args[0] == "merge":
                raise Error("simulated crash before Git moved")
            return real(path, *args, **kwargs)
        with mock.patch("dispatcher.gitops.git", side_effect=interrupted):
            with self.assertRaises(Error):
                integrate(self.hub, "T1")
        self.assertEqual(recover(self.hub)["state"], "decision")

    def test_diverged_integration_branch_rejects(self):
        self.ready()
        (self.repo / "other.txt").write_text("other")
        git(self.repo, "add", "other.txt")
        git(self.repo, "commit", "-m", "other change")
        with self.assertRaisesRegex(Error, "descend"):
            integrate(self.hub, "T1")

    def test_integration_lock_blocks_other_integrations(self):
        self.ready()
        self.ready("T2")
        from dispatcher import gitops
        real = gitops.git
        def interrupted(path, *args, **kwargs):
            if args and args[0] == "merge":
                raise Error("simulated interruption")
            return real(path, *args, **kwargs)
        with mock.patch("dispatcher.gitops.git", side_effect=interrupted):
            with self.assertRaises(Error):
                integrate(self.hub, "T1")
        with self.assertRaisesRegex(Error, "lock"):
            integrate(self.hub, "T2")
        recover(self.hub)
