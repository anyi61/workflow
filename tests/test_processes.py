import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
from unittest import mock

from dispatcher.db import Error
from dispatcher.gitops import git
from helpers import ROOT, RepoCase


class ProcessTests(RepoCase):
    def test_timeout_kills_parent_and_child_and_rejects_late_result(self):
        marker = self.root / "heartbeat"
        child = "from pathlib import Path;import time;p=Path(" + repr(str(marker)) + ");" + "\nwhile True: p.write_text(str(time.time()));time.sleep(.03)"
        parent = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c'," + repr(child) + "]);time.sleep(60)"
        self.config["executors"]["sleep"] = {"argv": [sys.executable, "-c", parent], "timeout": .8}
        self.prepare()
        run = self.hub.start_run("T1", "sleep")["run_id"]
        self.wait(lambda: marker.exists())
        self.assertTrue(self.hub._wait_cleanup(run))
        self.assertEqual(self.task()["state"], "decision")
        last = marker.read_text()
        time.sleep(.2)
        self.assertEqual(marker.read_text(), last)
        self.assertTrue(self.hub.record_review(run, {"findings": []}, "late")["late"])
        self.assertEqual(self.task()["state"], "decision")

    def test_task_timeout_kills_executor(self):
        self.config["total_timeout"] = .8
        self.config["executors"]["sleep"]["timeout"] = 60
        self.prepare()
        run = self.hub.start_run("T1", "sleep")["run_id"]
        self.assertTrue(self.hub._wait_cleanup(run))
        self.assertEqual(self.task()["state"], "decision")
        self.assertIn("total_timeout", [x["category"] for x in self.hub.events()])

    def test_cancel_stops_process_without_waiting_for_deadline(self):
        self.config["executors"]["sleep"]["timeout"] = 60
        self.prepare()
        run = self.hub.start_run("T1", "sleep")["run_id"]
        result = self.hub.cancel("T1", "user cancelled")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertTrue(self.hub._wait_cleanup(run))
        self.assertEqual(self.task()["state"], "cancelled")

    def test_residual_archive_and_reset_before_new_executor(self):
        self.prepare()
        run = self.begin()
        candidate = self.candidate(run)
        self.hub.cancel("T1", "end first attempt")
        # Arrange a retry after a recorded failure, retaining last candidate.
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='waiting' WHERE id='T1'")
        (self.wt / "output.txt").write_text("uncommitted edit")
        (self.wt / "new.txt").write_text("untracked")
        (self.wt / "ignored").mkdir()
        (self.wt / "ignored" / "scratch.txt").write_text("ignored residue")
        self.dispatch_checkpoint()
        retry = self.begin(executor="noop")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), candidate["commit"])
        self.assertEqual((self.wt / "output.txt").read_text(), "done")
        self.assertFalse((self.wt / "new.txt").exists())
        self.assertFalse((self.wt / "ignored").exists())
        archive = next((self.hub.directory / "archives" / "T1" / retry).glob("*.tar"))
        with tarfile.open(archive) as tar:
            self.assertEqual(tar.extractfile("output.txt").read(), b"uncommitted edit")
            self.assertEqual(tar.extractfile("new.txt").read(), b"untracked")
            self.assertEqual(tar.extractfile("ignored/scratch.txt").read(), b"ignored residue")

    def test_archive_failure_does_not_clean_residuals(self):
        self.prepare()
        run = self.begin()
        self.candidate(run)
        self.hub.cancel("T1", "arrange retry")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='waiting' WHERE id='T1'")
        (self.wt / "output.txt").write_text("must survive")
        self.dispatch_checkpoint()
        with mock.patch("dispatcher.gitops.tarfile.open", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Error, "archive failed"):
                self.hub.start_run("T1", "noop")
        self.assertEqual((self.wt / "output.txt").read_text(), "must survive")
        self.assertEqual(self.task()["infra"], 1)

    def test_missing_config_at_base_refuses_run(self):
        self.prepare()
        git(self.repo, "rm", "test.json")
        git(self.repo, "commit", "-m", "remove configuration")
        self.hub.freeze_card("T1", "HEAD")
        self.dispatch_checkpoint()
        with self.assertRaisesRegex(Error, "lacks test configuration"):
            self.hub.start_run("T1", "noop")
        self.assertEqual(self.task()["infra"], 1)

    def test_initialization_script_requires_explicit_test_config(self):
        self.prepare()
        self.begin()
        bash = shutil.which("bash")
        if not bash and os.name == "nt":
            possible = Path(shutil.which("git")).parent.parent / "bin" / "bash.exe"
            if possible.exists():
                bash = str(possible)
        if not bash:
            self.skipTest("Bash not installed")
        script = str(ROOT / "scripts" / "init-worktree.sh")
        good = subprocess.run([bash, script, str(self.wt), "test.json"], capture_output=True, timeout=10)
        bad = subprocess.run([bash, script, str(self.wt), "production.json"], capture_output=True, timeout=10)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(bad.returncode, 2)
        traversal = subprocess.run([bash, script, str(self.wt), "../test.json"], capture_output=True, timeout=10)
        self.assertEqual(traversal.returncode, 2)
