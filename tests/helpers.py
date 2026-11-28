import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from dispatcher.db import Error
from dispatcher.gitops import git
from dispatcher.integration import integrate
from dispatcher.lifecycle import Hub

ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP = "import sys;sys.path.insert(0,sys.argv.pop(1));from dispatcher.cli import main;sys.exit(main())"


def cli_args(state, *args):
    return [sys.executable, "-c", BOOTSTRAP, str(ROOT), "--state-root", str(state), "--project", "demo", *args]


def card():
    return {"title": "Create output", "task_type": "code", "dependencies": [], "acceptance": {
        "main_path": [{"id": "A1", "text": "output.txt contains done", "requirement_ids": ["R1"],
                       "verification": {"method": "program", "check_id": "unit", "details": "unit exits zero"}}],
        "boundaries": [{"id": "A2", "text": "explicit test configuration is present", "requirement_ids": ["R1"],
                        "verification": {"method": "ai_review", "details": "inspect test.json"}}],
        "non_goals": [{"id": "A3", "text": "no network calls", "requirement_ids": ["R1"],
                       "verification": {"method": "ai_review", "details": "inspect diff for network calls"}}]}}


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-alpha-")
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / "test.json").write_text('{"mode":"test"}\n', encoding="utf-8")
        (self.repo / "lock.json").write_text('{}\n', encoding="utf-8")
        (self.repo / ".gitignore").write_text('ignored/\n', encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.state = self.root / "state"
        self.worktrees = self.root / "worktrees"
        self.wt = self.worktrees / "T1"
        executor = ("from pathlib import Path;import subprocess;"
                    "Path('output.txt').write_text('done');"
                    "subprocess.run(['git','add','output.txt'],check=True);"
                    "subprocess.run(['git','-c','core.hooksPath=','commit','-m','candidate','--allow-empty'],check=True)")
        check = "from pathlib import Path;assert Path('output.txt').read_text()=='done'"
        self.config = {"goal": "test alpha", "repo": str(self.repo), "integration_branch": "main",
                       "allowed_roots": [str(self.worktrees)], "test_configs": ["test.json"],
                       "lock_files": ["lock.json"], "total_timeout": 60,
                       "requirements": [{"id": "R1", "text": "output done", "approval_ref": "test approval"}],
                       "milestones": [{"id": "M1", "description": "alpha"}],
                       "executors": {"build": {"argv": [sys.executable, "-c", executor], "timeout": 10},
                                     "noop": {"argv": [sys.executable, "-c", "pass"], "timeout": 10},
                                     "sleep": {"argv": [sys.executable, "-c", "import time;time.sleep(60)"], "timeout": .3},
                                     "crash": {"argv": [sys.executable, "-c", "raise SystemExit(9)"], "timeout": 10}},
                       "checks": {"unit": {"argv": [sys.executable, "-c", check], "timeout": 10}}}
        self.hub = None

    def init(self):
        hub = Hub(self.state, "demo", initialize=True)
        hub.init_project(self.config)
        self.hub = hub
        return self.hub

    def prepare(self, task="T1", data=None):
        if self.hub is None:
            self.init()
        self.hub.draft_card(task, data or card(), str(self.worktrees / task))
        self.hub.freeze_card(task, self.base)
        self.dispatch_checkpoint(task)

    def dispatch_checkpoint(self, task="T1"):
        self.hub.checkpoint(task, "dispatch", {"why_now": "milestone", "dependencies": "none", "verification": "unit and review"})

    def task(self, task="T1"):
        return self.hub.status(task)["tasks"][0]

    def wait(self, predicate, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(.03)
        if self.hub:
            logs = list((self.hub.directory / "logs").glob("*/supervisor.log"))
            detail = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in logs)
        else:
            detail = ""
        self.fail("timed out waiting for condition\n" + detail)

    def begin(self, task="T1", executor="build"):
        result = self.hub.start_run(task, executor)
        run = result["run_id"]
        self.wait(lambda: next(r for r in self.hub.status()["runs"] if r["id"] == run)["executor_done"])
        return run

    def candidate(self, run):
        return self.hub.record_candidate(run)

    def review(self, run, findings=None):
        with self.hub.ledger.read() as db:
            r = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            t = db.execute("SELECT * FROM tasks WHERE id=?", (r["task_id"],)).fetchone()
            c = db.execute("SELECT * FROM candidates WHERE id=?", (t["candidate_id"],)).fetchone()
        return {"candidate_id": c["id"], "card_version": r["version"], "commit": c["commit_sha"], "findings": findings or []}

    def ready(self, task="T1"):
        self.prepare(task)
        run = self.begin(task)
        self.candidate(run)
        self.assertTrue(self.hub.record_verify(run, "checks")["result"]["passed"])
        self.hub.record_review(run, self.review(run), "review")
        self.hub.checkpoint(task, "collect", {"completed": "all", "obstacles": "none", "next_step": "integrate"}, run)
        return run

    def cli(self, *args):
        return subprocess.run(cli_args(self.state, *args), capture_output=True, text=True, encoding="utf-8", timeout=15)

    def tearDown(self):
        if self.hub:
            for t in self.hub.status()["tasks"]:
                if t["state"] not in ("done", "cancelled"):
                    try:
                        self.hub.cancel(t["id"], "test cleanup")
                    except Error:
                        pass
            for r in self.hub.status()["runs"]:
                self.hub._wait_cleanup(r["id"])
        # Windows may still hold the supervisor log very briefly after cleanup commit.
        for i in range(30):
            try:
                self.temp.cleanup()
                break
            except PermissionError:
                if i == 29:
                    raise
                time.sleep(.05)
